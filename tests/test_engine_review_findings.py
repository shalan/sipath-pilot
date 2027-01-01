# SPDX-License-Identifier: Apache-2.0
"""Regression tests for the independent review of PR A2 (the execution engine).

One section per finding, numbered as in the review. Each section pins the
behaviour the reviewed commit (26e50b5) got wrong, at the transition where it
went wrong, and where it matters also after an interruption at that point.
"""

from __future__ import annotations

import contextlib
import copy
import dataclasses
import json
import math
import os
import sys
import time

import pytest

from pilot.canonical import digest
from pilot.cli.campaign import _policy_argv
from pilot.conformance import hello
from pilot.contracts import check_record
from pilot.controller.checks import check_proposal, value_allowed
from pilot.controller.engine import CANCEL_POLLS, EngineError
from pilot.controller.grade import cost, failed_checks
from pilot.controller.session import BACKLOG, PolicySession
from pilot.controller.state import LedgerError, replay
from pilot.units import convert
from pilot.workers.base import JobStatus, WorkerError, identity_problem, report_problem
from pilot.workers.sim import SimWorker
from support.harness import (
    BUDGETS,
    OPTIMUM,
    Campaign,
    check_invariants,
    fault,
    grid,
    manifest,
    scripted,
    variant,
)
from test_recovery import SLOW, crash, renumber, resume

STOP = {"kind": "stop", "reason": "done"}
READ = {"kind": "read", "target": "base.0/sta/setup"}
QUICK = {"max_reply_bytes": 65536, "reply_deadline_seconds": 0.4, "max_corrections": 1}
SHORT_STEP = {"measurement/timeouts": {"step_seconds": 20, "episode_seconds": 14400}}
ONE_VARIANT = [variant(0.6), STOP]


def sim(*faults, **settings):
    return {**OPTIMUM, "faults": list(faults), **settings}


def campaign(tmp_path, steps=ONE_VARIANT, settings=None, driver=scripted, **changes):
    record = manifest(**changes)
    return Campaign(tmp_path, record, driver(tmp_path / "scripts", steps), settings or OPTIMUM)


def interrupted(tmp_path, kind, nth, mode, steps=ONE_VARIANT, settings=SLOW, driver=scripted, **ch):
    """A campaign whose controller died at the ``nth`` event of ``kind``."""
    probe = campaign(tmp_path / "probe", steps, settings, driver, **ch)
    with contextlib.suppress(EngineError):
        probe.run()
    at = [index for index, name in enumerate(probe.kinds()) if name == kind][nth]
    run = campaign(tmp_path / "run", steps, settings, driver, **ch)
    assert crash(run, at, mode) == kind
    return run


def job_of(run, attempt):
    return next(job for job in run.jobs() if job["record"]["attempt"] == attempt)


def result_of(run, attempt):
    return next(result for result in run.results() if result["attempt"] == attempt)


def completion_of(run, attempt):
    return next(e for e in run.of("completion") if e.get("attempt") == attempt)


def started(run):
    return sorted(job["record"]["attempt"] for job in run.jobs())


# == 01 == a pending cancellation starts no work ============================


def test_01_a_cancel_pending_at_resume_starts_no_job_for_a_reserved_variant(tmp_path):
    run = interrupted(tmp_path, "reservation", 1, "after")
    assert run.state().in_flight().status == "reserved" and started(run) == ["base.0"]
    run.cancel = True
    state = resume(run)
    assert started(run) == ["base.0"], "the reserved variant never reached the worker"
    assert [e["attempt"] for e in run.of("dispatch")] == ["base.0"]
    assert run.of("reconciliation")[0]["payload"]["finding"] == "not_dispatched"
    cancellation = run.of("cancellation")[0]
    assert (cancellation["attempt"], cancellation["payload"]) == ("var.1", {"reason": "operator"})
    completion = completion_of(run, "var.1")
    assert completion["payload"]["status"] == "cancelled" and "job" not in completion["payload"]
    assert completion["charge"] == {"proposals": 1, "trials": 0}
    result = result_of(run, "var.1")
    assert result["outcome"] == "cancelled"
    assert result["execution"] == {"status": "not_dispatched", "exit_code": None}
    assert state.nomination == {"attempt": "base.0", "reason": "cancelled", "improved": False}
    check_invariants(run)


def test_01_a_cancel_pending_at_resume_starts_no_baseline(tmp_path):
    run = interrupted(tmp_path, "reservation", 0, "after")
    run.cancel = True
    state = resume(run)
    assert run.jobs() == [] and not run.of("dispatch")
    assert result_of(run, "base.0")["origin"] == "baseline"
    assert state.nomination == {"attempt": None, "reason": "cancelled", "improved": False}
    check_invariants(run)


def test_01_a_job_the_lost_process_did_start_is_adopted_then_cancelled(tmp_path):
    """The lease is reconciled first: a job that exists is stopped, not orphaned."""
    run = interrupted(tmp_path, "dispatch", 1, "before")
    assert started(run) == ["base.0", "var.1"] and run.state().in_flight().job is None
    run.cancel = True
    state = resume(run)
    assert run.of("reconciliation")[0]["payload"]["finding"] == "reattached"
    assert run.of("cancellation")[0]["payload"]["job"] == job_of(run, "var.1")["job"]
    assert job_of(run, "var.1")["state"] == "cancelled"
    assert len(run.jobs()) == 2, "and no second job was started to cancel"
    assert completion_of(run, "var.1")["charge"]["trials"] == 1
    assert state.nomination["reason"] == "cancelled"
    check_invariants(run)


def test_01_a_withdrawal_interrupted_halfway_still_starts_nothing(tmp_path):
    run = interrupted(tmp_path, "reservation", 1, "after")
    run.cancel = True
    run.worker = run.new_worker()
    # Resume writes preflight, reconciliation, cancellation. Die on the cancellation.
    assert crash(run, run.state().count + 2, "after") == "cancellation"
    assert run.state().in_flight().cancelling == "operator"
    run.cancel = False  # the request file is gone; the recorded cancellation still stands
    state = resume(run)
    assert "var.1" not in started(run) and len(run.of("cancellation")) == 1
    assert state.attempts["var.1"].status == "cancelled"
    check_invariants(run)


# == 02 == a cancellation ends only when the worker confirms it =============


def test_02_an_unreachable_worker_leaves_the_cancellation_pending(tmp_path):
    hung = {"attempt": "var.1", "kind": "cancel_error", "hang": True, "times": 1}
    run = campaign(tmp_path, settings=sim(hung), **SHORT_STEP)
    with pytest.raises(EngineError, match="may still be running"):
        run.run()
    state = run.state()
    assert not state.closed, "the episode is not closed over a job nobody stopped"
    assert state.in_flight().attempt == "var.1" and state.in_flight().cancelling == "deadline"
    assert job_of(run, "var.1")["state"] == "running"
    assert len(run.of("completion")) == 1 and not run.of("nomination")
    state = resume(run)
    assert state.closed and len(run.of("cancellation")) == 1
    assert run.of("reconciliation")[0]["payload"]["finding"] == "reattached"
    completion = completion_of(run, "var.1")
    assert completion["payload"]["status"] == "timed_out"
    assert completion["charge"]["wall_seconds"] > 0, "what the job used is still charged"
    assert job_of(run, "var.1")["state"] == "cancelled"
    check_invariants(run)


def test_02_a_job_that_keeps_running_keeps_the_campaign_open(tmp_path):
    ignored = {"attempt": "var.1", "kind": "cancel_ignored", "hang": True}
    run = campaign(tmp_path, settings=sim(ignored), **SHORT_STEP)
    for _ in range(2):
        with pytest.raises(EngineError, match="still running"):
            resume(run)
        state = run.state()
        assert not state.closed and state.in_flight().cancelling == "deadline"
        assert len(run.of("completion")) == 1 and len(run.of("cancellation")) == 1
    # The worker finally stops the job.
    path = next(p for p in (tmp_path / "worker").glob("*.json") if "var.1" in p.read_text())
    held = json.loads(path.read_text())
    path.write_text(json.dumps({**held, "state": "cancelled"}))
    state = resume(run)
    assert state.closed and completion_of(run, "var.1")["payload"]["status"] == "timed_out"
    check_invariants(run)


def test_02_a_job_that_stops_late_is_waited_for(tmp_path):
    slow = {"attempt": "var.1", "kind": "cancel_slow", "hang": True, "polls": 3}
    assert slow["polls"] < CANCEL_POLLS
    run = campaign(tmp_path, settings=sim(slow), **SHORT_STEP)
    state = run.run()
    assert state.closed and job_of(run, "var.1")["state"] == "cancelled"
    kinds = run.kinds()
    assert kinds.index("cancellation") < kinds.index("completion", kinds.index("cancellation"))
    assert completion_of(run, "var.1")["payload"]["status"] == "timed_out"
    check_invariants(run)


class Unreachable(SimWorker):
    def cancel(self, job):
        raise WorkerError("the worker cannot be reached", transient=True)


def test_02_an_operator_cancel_is_not_recorded_done_until_the_job_stopped(tmp_path):
    run = campaign(tmp_path, settings=SLOW)
    run.worker = Unreachable(run.root / "worker", run.record, run.sim)
    with pytest.raises(EngineError, match="may still be running"):
        run.run(cancelled=lambda: len(run.worker.submissions) == 2)
    state = run.state()
    assert not state.closed and state.in_flight().cancelling == "operator"
    assert job_of(run, "var.1")["state"] == "running"
    run.cancel = True
    state = resume(run)
    assert job_of(run, "var.1")["state"] == "cancelled"
    assert completion_of(run, "var.1")["payload"]["status"] == "cancelled"
    assert state.nomination == {"attempt": "base.0", "reason": "cancelled", "improved": False}
    check_invariants(run)


class Forgetful(SimWorker):
    def cancel(self, job):
        raise WorkerError("no such job", transient=False)

    def lookup(self, lease):
        return None if self.submissions[1:] == [lease] else super().lookup(lease)


def test_02_a_worker_that_no_longer_knows_the_job_is_not_taken_as_a_confirmation(tmp_path):
    run = campaign(tmp_path, settings=sim({"attempt": "var.1", "kind": "hang"}), **SHORT_STEP)
    run.worker = Forgetful(run.root / "worker", run.record, run.sim)
    state = run.run()
    quarantine = run.of("reconciliation")[0]["payload"]
    assert (quarantine["finding"], quarantine["reason"]) == ("quarantined", "unknown_job")
    assert state.attempts["var.1"].status == "quarantined"
    assert result_of(run, "var.1")["execution"] == {"status": "quarantined", "exit_code": None}
    assert result_of(run, "var.1")["costs"]["trials"] == 1
    check_invariants(run)


# == 03 == a retry draws on the budget like any other job ===================

TRANSIENT_BASELINE = {"attempt": "base.0", "kind": "fail", "transient": True}


def budgets(**extra):
    return {"task/budgets": {**BUDGETS, **extra}}


@pytest.mark.parametrize(
    ("changes", "limit", "reason"),
    [
        (budgets(max_wall_seconds=4), "max_wall_seconds", "budget"),
        (budgets(max_cpu_seconds=12), "max_cpu_seconds", "budget"),
        (budgets(max_trials=1), "max_trials", "budget"),
        (
            {"measurement/timeouts": {"step_seconds": 4, "episode_seconds": 4}},
            "episode_seconds",
            "deadline",
        ),
    ],
)
def test_03_a_failed_baseline_is_not_retried_past_a_limit(tmp_path, changes, limit, reason):
    run = campaign(tmp_path, settings=sim(TRANSIENT_BASELINE), **changes)
    state = run.run()
    completion = completion_of(run, "base.0")
    assert completion["payload"]["transient"] is True
    assert completion["payload"]["no_retry"] == limit
    assert [e["attempt"] for e in run.of("reservation")] == ["base.0"]
    assert len(run.jobs()) == 1
    assert state.charged == {"trials": 1, "cpu_seconds": 12.0, "wall_seconds": 4.0}
    assert state.nomination == {"attempt": None, "reason": reason, "improved": False}
    check_invariants(run)


def test_03_a_failed_variant_is_not_retried_past_the_trial_limit(tmp_path):
    flaky = {"attempt": "var.1", "kind": "fail", "transient": True}
    run = campaign(tmp_path, settings=sim(flaky), **budgets(max_trials=2))
    state = run.run()
    assert completion_of(run, "var.1")["payload"]["no_retry"] == "max_trials"
    assert [e["attempt"] for e in run.of("reservation")] == ["base.0", "var.1"]
    assert state.charged["trials"] == 2
    assert state.nomination == {"attempt": "base.0", "reason": "budget", "improved": False}
    check_invariants(run)


def test_03_a_retry_the_budget_covers_still_happens(tmp_path):
    flaky = {"attempt": "var.1", "kind": "fail", "transient": True}
    run = campaign(tmp_path, settings=sim(flaky), **budgets(max_trials=3))
    state = run.run()
    assert "no_retry" not in completion_of(run, "var.1")["payload"]
    assert [e["attempt"] for e in run.of("reservation")] == ["base.0", "var.1", "var.1.r1"]
    assert state.charged["trials"] == 3 and state.incumbent == "var.1.r1"
    check_invariants(run)


def test_03_no_limit_is_exceeded_by_a_retry_whatever_fails(tmp_path):
    limits = {"max_trials": 3, "max_wall_seconds": 12, "max_cpu_seconds": 36}
    for index, attempt in enumerate(("base.0", "var.1", "var.2")):
        flaky = {"attempt": attempt, "kind": "fail", "transient": True}
        run = Campaign(
            tmp_path / str(index), manifest(**budgets(**limits)), grid(points=5), sim(flaky)
        )
        state = run.run()
        assert state.charged["trials"] <= 3
        assert state.charged["wall_seconds"] <= 12 and state.charged["cpu_seconds"] <= 36
        check_invariants(run)


def test_03_the_decision_not_to_retry_survives_a_restart(tmp_path):
    run = interrupted(
        tmp_path,
        "completion",
        0,
        "after",
        settings=sim(TRANSIENT_BASELINE),
        **budgets(max_trials=1),
    )
    assert run.state().attempts["base.0"].no_retry == "max_trials"
    state = resume(run)
    assert len(run.jobs()) == 1 and state.nomination["reason"] == "budget"


def test_03_replay_refuses_a_retry_that_was_forgone(tmp_path):
    run = campaign(tmp_path, settings=sim({"attempt": "var.1", "kind": "fail", "transient": True}))
    run.run()
    events = run.events()
    at = events.index(completion_of(run, "var.1"))
    forged = copy.deepcopy(events)
    forged[at]["payload"]["no_retry"] = "max_trials"
    with pytest.raises(LedgerError, match="not awaiting a retry"):
        replay(forged)


# == 04 == a terminal policy loss stays terminal after a restart ============

SILENT = [{"action": variant(0.6)}, {"hang": True}]


def test_04_a_restart_after_a_policy_timeout_asks_nothing_more(tmp_path):
    run = interrupted(
        tmp_path, "rejection", 0, "after", SILENT, OPTIMUM, fault, **{"task/limits": QUICK}
    )
    before = run.state()
    assert before.protocol_lost and not before.closed
    assert run.of("rejection")[0]["payload"]["fatal"] is True
    state = resume(run)
    assert len(run.of("observation")) == 2, "no further request was sent"
    assert run.rejection_codes() == ["infrastructure.policy_timeout"]
    assert state.charged["turns"] == before.charged["turns"], "and no further turn charged"
    assert state.nomination == {"attempt": "var.1", "reason": "protocol_error", "improved": True}
    check_invariants(run)


def test_04_replay_refuses_a_request_after_a_terminal_loss(tmp_path):
    run = campaign(tmp_path, SILENT, driver=fault, **{"task/limits": QUICK})
    run.run()
    events = run.events()
    again = {**run.of("observation")[1], "request": "req-0003"}
    with pytest.raises(LedgerError, match="lost for the rest of the episode"):
        replay(renumber([*events[:-1], again]))


def test_04_a_request_asked_again_after_a_restart_names_the_one_it_replaces(tmp_path):
    run = interrupted(tmp_path, "observation", 0, "after")
    state = resume(run)
    lost = run.of("rejection")[0]
    assert lost["payload"]["code"] == "infrastructure.policy_lost"
    assert lost["payload"]["fatal"] is False and lost["charge"] == {"turns": 1}
    first, second = run.of("observation")[:2]
    assert "reissue_of" not in first["payload"]
    assert second["payload"]["reissue_of"] == first["request"]
    assert run.observations()[1]["last"]["request"] == first["request"]
    assert all("reissue_of" not in e["payload"] for e in run.of("observation")[2:])
    assert state.closed
    check_invariants(run)


# == 05 == one key names one proposal, whatever its kind ====================


def keyed(action, key):
    return {"action": action, "override": {"idempotency_key": key}}


@pytest.mark.parametrize("first", [READ, {"kind": "abstain", "reason": "thinking"}])
def test_05_a_key_used_by_a_read_or_abstention_cannot_carry_a_variant(tmp_path, first):
    steps = [keyed(first, "k-1"), keyed(variant(0.6), "k-1"), {"action": STOP}]
    run = campaign(tmp_path, steps, driver=fault)
    state = run.run()
    assert run.rejection_codes() == ["policy.key_reuse_conflict"]
    assert [e["attempt"] for e in run.of("reservation")] == ["base.0"]
    assert started(run) == ["base.0"], "the changed proposal never reached dispatch"
    assert state.nomination["attempt"] == "base.0"
    check_invariants(run)


def test_05_a_corrected_proposal_may_not_keep_its_key(tmp_path):
    steps = [keyed(variant(9.9), "k-2"), keyed(variant(0.6), "k-2"), {"action": STOP}]
    run = campaign(tmp_path, steps, driver=fault, **{"task/limits": QUICK})
    run.run()
    assert run.rejection_codes() == ["policy.value_out_of_bounds", "policy.key_reuse_conflict"]
    assert started(run) == ["base.0"]
    check_invariants(run)


def test_05_a_corrected_proposal_under_a_new_key_is_accepted(tmp_path):
    steps = [{"action": variant(9.9)}, {"action": variant(0.6)}, {"action": STOP}]
    run = campaign(tmp_path, steps, driver=fault, **{"task/limits": QUICK})
    run.run()
    assert run.rejection_codes() == ["policy.value_out_of_bounds"]
    assert started(run) == ["base.0", "var.1"]
    check_invariants(run)


def test_05_an_exact_repeat_of_an_accepted_read_is_a_repeat_not_a_conflict(tmp_path):
    steps = [{"action": READ, "then": [{"repeat": True}]}, {"action": STOP}]
    run = campaign(tmp_path, steps, driver=fault)
    state = run.run()
    proposals = run.of("proposal")
    assert len(proposals) == 3 and not run.of("rejection")
    assert proposals[1]["payload"]["duplicate_of"] == "req-0001.reply.0"
    assert state.nomination["reason"] == "stopped"


def test_05_the_engine_and_the_conformance_suite_apply_one_key_rule():
    """What conformance asks of a policy is exactly what the controller enforces."""
    first = {"idempotency_key": "k", "campaign": "c", "marker": 1}
    changed = {**first, "marker": 2}
    observation = {"campaign": "c"}
    seen = {"k": digest(first)}
    refusal = check_proposal(changed, digest(changed), observation, {}, None, seen)
    assert (refusal.code, refusal.pointer) == ("policy.key_reuse_conflict", "/idempotency_key")


def test_05_replay_refuses_a_key_used_twice(tmp_path):
    run = campaign(tmp_path, [READ, variant(0.6), STOP])
    run.run()
    events = copy.deepcopy(run.events())
    key = run.of("proposal")[0]["idempotency_key"]
    for event in events:
        if event["kind"] in ("proposal", "reservation") and event.get("attempt") != "base.0":
            event["idempotency_key"] = key
    with pytest.raises(LedgerError, match="reuses an idempotency key"):
        replay(events)


# == 06 == one check identity, one status ===================================


def passing(record):
    return [{"name": check["name"], "status": "pass"} for check in record["task"]["checks"]]


@pytest.mark.parametrize("order", ["pass_first", "fail_first"])
def test_06_a_report_that_contradicts_itself_is_refused_in_either_order(tmp_path, order):
    record = manifest()
    checks = passing(record)
    denial = {"name": checks[0]["name"], "status": "fail"}
    checks = [*checks, denial] if order == "pass_first" else [denial, *checks]
    assert "more than once" in report_problem(
        {
            "schema": "pilot.job-report/v1",
            "run": "r",
            "graph": "g",
            "promoted": True,
            "checks": checks,
            "measurements": [],
            "artifacts": [],
            "reports": [],
        }
    )
    patch = {"attempt": "var.1", "kind": "patch_report", "patch": {"checks": checks}}
    run = campaign(tmp_path, settings=sim(patch))
    state = run.run()
    completion = completion_of(run, "var.1")["payload"]
    assert (completion["status"], completion["code"]) == ("failed", "infrastructure.tool_error")
    assert not run.of("visible_grade"), "nothing in an ambiguous report is graded"
    assert state.nomination == {"attempt": "base.0", "reason": "stopped", "improved": False}
    check_invariants(run)


def test_06_a_check_stated_per_corner_passes_only_if_every_corner_passes():
    task = {"checks": [{"name": "sta.setup", "required": True, "min_level": "L1"}]}
    fast = {"name": "sta.setup", "corner": "ff", "status": "pass"}
    slow = {"name": "sta.setup", "corner": "ss", "status": "fail"}
    for checks in ([fast, slow], [slow, fast]):
        report = {
            "schema": "pilot.job-report/v1",
            "run": "r",
            "graph": "g",
            "promoted": True,
            "checks": checks,
            "measurements": [],
            "artifacts": [],
            "reports": [],
        }
        assert report_problem(report) is None, "different corners are different identities"
        assert failed_checks(task, report) == ("sta.setup",)
    assert failed_checks(task, {"checks": [fast, {**slow, "status": "pass"}]}) == ()
    assert failed_checks(task, {"checks": []}) == ("sta.setup",)


def test_06_a_measurement_stated_twice_is_refused_too():
    twice = [
        {"name": "cell_area", "value": 1.0, "unit": "um^2"},
        {"name": "cell_area", "value": 2.0, "unit": "um^2"},
    ]
    report = {
        "schema": "pilot.job-report/v1",
        "run": "r",
        "graph": "g",
        "promoted": True,
        "checks": [],
        "measurements": twice,
        "artifacts": [],
        "reports": [],
    }
    assert "more than once" in report_problem(report)


# == 07 == a cost is compared in its declared unit ==========================


def energy_campaign(tmp_path, value, unit):
    record = manifest()
    corner = record["platform"]["corners"][0]["name"]
    mode = record["task"]["constraints"]["modes"][0]
    record["measurement"]["objective"]["costs"] = [
        {"metric": "energy_per_op", "unit": "pJ", "corner": corner, "mode": mode}
    ]
    assert check_record(record, "pilot.campaign/v1") == []
    measured = {"kind": "measure", "metric": "energy_per_op"}
    faults = sim(
        {**measured, "attempt": "base.0", "value": 1.0, "unit": "pJ"},
        {**measured, "attempt": "var.1", "value": value, "unit": unit},
    )
    return Campaign(tmp_path, record, scripted(tmp_path / "s", ONE_VARIANT), faults)


def test_07_half_a_nanojoule_is_not_better_than_one_picojoule(tmp_path):
    run = energy_campaign(tmp_path, 0.5, "nJ")
    state = run.run()
    grade = run.of("visible_grade")[0]["payload"]
    assert grade["outcome"] == "regressed" and grade["incumbent"] is False
    assert grade["log_gain"] == pytest.approx(math.log(1 / 500))
    assert state.nomination == {"attempt": "base.0", "reason": "stopped", "improved": False}
    check_invariants(run)


@pytest.mark.parametrize(("value", "unit"), [(0.5, "pJ"), (500.0, "fJ"), (5e-13, "J")])
def test_07_the_same_energy_in_any_known_unit_is_the_same_improvement(tmp_path, value, unit):
    run = energy_campaign(tmp_path, value, unit)
    run.run()
    grade = run.of("visible_grade")[0]["payload"]
    assert grade["outcome"] == "improved"
    assert grade["log_gain"] == pytest.approx(math.log(2))


@pytest.mark.parametrize("unit", ["bananas", "ns", "pj", ""])
def test_07_a_unit_that_cannot_be_converted_is_not_a_cost(tmp_path, unit):
    run = energy_campaign(tmp_path, 0.5, unit or "W")
    state = run.run()
    grade = run.of("visible_grade")[0]["payload"]
    assert grade["outcome"] == "check_failed"
    assert grade["failed_checks"] == ["objective.energy_per_op"]
    assert state.incumbent == "base.0"


def test_07_a_cost_is_the_measurement_under_the_declared_conditions():
    wanted = {"metric": "energy_per_op", "unit": "pJ", "corner": "tt", "mode": "func"}
    at = {"name": "energy_per_op", "value": 2.0, "unit": "pJ", "corner": "tt", "mode": "func"}
    assert cost({"measurements": [at]}, wanted) == 2.0
    for other in (
        {**at, "corner": "ss"},
        {**at, "mode": "scan"},
        {**at, "workload": "idle"},
        {k: v for k, v in at.items() if k != "corner"},
    ):
        assert cost({"measurements": [other]}, wanted) is None
    assert cost({"measurements": [at, {**at, "corner": "ss"}]}, wanted) == 2.0
    assert cost({"measurements": [at, dict(at)]}, wanted) is None, "stated twice is ambiguous"


def test_07_conversion_is_exact_within_a_dimension_and_refused_across():
    assert convert(0.5, "nJ", "pJ") == 500.0
    assert convert(1500, "ps", "ns") == 1.5
    assert convert(2, "mm^2", "um^2") == 2e6
    assert convert(3, "widgets", "widgets") == 3.0, "an unknown unit equals only itself"
    for value, unit, to in (
        (1, "ns", "pJ"),
        (1, "widgets", "gadgets"),
        (1, "pj", "pJ"),
        (float("nan"), "ns", "ns"),
        (float("inf"), "ns", "ps"),
        (True, "ns", "ns"),
        (1e300, "J", "aJ"),
    ):
        assert convert(value, unit, to) is None


def test_07_a_campaign_states_the_unit_and_conditions_of_every_cost(example):
    campaign_record = example("campaign")
    for cost_ in campaign_record["measurement"]["objective"]["costs"]:
        assert {"metric", "unit"} <= set(cost_)
    campaign_record["measurement"]["objective"]["costs"] = ["cell_area"]
    assert [issue.stage for issue in check_record(campaign_record)] == ["schema"]


# == 08 == a report is a success only if everything built from it is valid ==

UNUSABLE = [
    {"reports": ["not a reference!"]},
    {"reports": [5]},
    {"run": "not an identifier!"},
    {"graph": "g " * 200},
    {"measurements": [{"name": "cell_area", "value": 1.0, "unit": "um^2", "corner": "no good!"}]},
    {"measurements": [{"name": "cell_area", "value": 1.0, "unit": ""}]},
    {"artifacts": [{"role": "netlist"}]},
]


@pytest.mark.parametrize("patch", UNUSABLE, ids=lambda patch: next(iter(patch)))
@pytest.mark.parametrize("attempt", ["base.0", "var.1"])
def test_08_an_unusable_report_fails_the_job_and_never_blocks_a_resume(tmp_path, attempt, patch):
    broken = {"attempt": attempt, "kind": "patch_report", "patch": patch}
    run = campaign(tmp_path, settings=sim(broken))
    state = run.run()
    assert state.closed, "the campaign ends; it is not left unable to continue"
    completion = completion_of(run, attempt)["payload"]
    assert (completion["status"], completion["code"]) == ("failed", "infrastructure.tool_error")
    assert attempt not in (state.baseline, state.incumbent)
    assert resume(run) == state, "and it can still be opened and replayed afterwards"
    check_invariants(run)


# == 09 == a read that was not delivered is not recorded as a read ==========


def test_09_a_failed_read_is_recorded_as_a_failure_and_keeps_its_charge(tmp_path):
    broken = {"attempt": "base.0", "kind": "read_error"}
    run = campaign(tmp_path, [READ, STOP], sim(broken))
    state = run.run()
    settled = next(e for e in run.of("completion") if "request" in e)
    assert settled["payload"]["status"] == "failed"
    assert settled["payload"]["code"] == "infrastructure.tool_error"
    assert "content" not in settled["payload"]
    result = run.record_of(settled["payload"]["result"])
    assert result["outcome"] == "infrastructure_error"
    assert result["rejection_code"] == "infrastructure.tool_error"
    assert result["execution"] == {"status": "not_dispatched", "exit_code": None}
    assert result["costs"]["turns"] == 1 and "idempotency_key" in result
    after = run.observations()[1]
    assert "read" not in after
    assert after["last"]["outcome"] == "infrastructure_error"
    assert after["last"]["rejection_code"] == "infrastructure.tool_error"
    assert state.charged["turns"] == 2 and state.nomination["reason"] == "stopped"
    check_invariants(run)


def test_09_a_delivered_read_is_stored_and_shown_without_asking_again(tmp_path):
    class Counting(SimWorker):
        reads = 0

        def read(self, attempt, target):
            type(self).reads += 1
            return super().read(attempt, target)

    run = campaign(tmp_path, [READ, STOP])
    run.worker = Counting(run.root / "worker", run.record, run.sim)
    run.run()
    settled = next(e for e in run.of("completion") if "request" in e)["payload"]
    assert settled["status"] == "succeeded" and settled["truncated"] is False
    shown = run.observations()[1]["read"]
    assert shown["target"] == READ["target"] and shown["content"].startswith("simulated report")
    store = run.store()
    assert store.get_bytes(settled["content"]).decode() == shown["content"]
    store.close()
    assert Counting.reads == 1
    check_invariants(run)


def test_09_an_unreachable_worker_pauses_the_read_and_a_resume_delivers_it(tmp_path):
    flaky = {"attempt": "base.0", "kind": "read_error", "transient": True, "times": 1}
    run = campaign(tmp_path, [READ, STOP], sim(flaky))
    with pytest.raises(EngineError, match="cannot be reached to read"):
        run.run()
    state = run.state()
    assert state.request.pending["kind"] == "read", "the accepted read is still to be settled"
    assert not [e for e in run.of("completion") if "request" in e]
    state = resume(run)
    first = [e for e in run.of("proposal") if e["request"] == "req-0001"]
    assert len(first) == 1, "the recorded proposal is decided, not asked for again"
    assert run.observations()[1]["read"]["content"].startswith("simulated report")
    assert state.closed
    check_invariants(run)


def test_09_replay_refuses_a_read_that_succeeded_without_delivering(tmp_path):
    run = campaign(tmp_path, [READ, STOP])
    run.run()
    events = copy.deepcopy(run.events())
    settled = next(e for e in events if e["kind"] == "completion" and "request" in e)
    del settled["payload"]["content"]
    with pytest.raises(LedgerError, match="delivered exactly when it succeeds"):
        replay(events)


# == 10 == nothing is nominated over unsettled work =========================


def closing(run, attempt="base.0"):
    return {
        **run.of("nomination")[0],
        "attempt": attempt,
        "payload": {"reason": "cancelled", "improved": False},
    }


def test_10_replay_refuses_a_nomination_over_an_ungraded_candidate(tmp_path):
    run = campaign(tmp_path)
    run.run()
    events = run.events()
    done = events.index(completion_of(run, "var.1"))
    with pytest.raises(LedgerError, match="awaits its grade"):
        replay(renumber([*events[: done + 1], closing(run)]))


def test_10_replay_refuses_a_nomination_over_an_undecided_proposal(tmp_path):
    run = campaign(tmp_path)
    run.run()
    events = run.events()
    received = events.index(run.of("proposal")[0])
    with pytest.raises(LedgerError, match="accepted proposal is unsettled"):
        replay(renumber([*events[: received + 1], closing(run)]))


def test_10_the_engine_grades_before_it_honours_a_cancellation(tmp_path):
    run = interrupted(tmp_path, "visible_grade", 0, "before")
    assert run.state().awaiting_grade().attempt == "var.1"
    run.cancel = True
    state = resume(run)
    assert run.kinds().index("visible_grade") < run.kinds().index("nomination")
    assert state.nomination == {"attempt": "var.1", "reason": "cancelled", "improved": True}


# == 11 == a policy command keeps the interpreter the operator chose ========


def test_11_a_linked_interpreter_is_made_absolute_not_followed(tmp_path, monkeypatch):
    (tmp_path / "venv" / "bin").mkdir(parents=True)
    link = tmp_path / "venv" / "bin" / "python"
    link.symlink_to(sys.executable)
    script = tmp_path / "policy.py"
    script.write_text("")
    monkeypatch.chdir(tmp_path)
    argv = _policy_argv(["venv/bin/python", "policy.py", "--name", "x"])
    assert argv == [str(link), str(script), "--name", "x"]
    assert os.path.realpath(argv[0]) != argv[0], "the link itself is what runs"
    assert _policy_argv(["./venv/../venv/bin/python"]) == [str(link)]


# == 12 == only the baseline answers no request =============================

BASELINE_ENDINGS = {
    "baseline": ({}, {"status": "succeeded", "exit_code": 0}),
    "check_failed": (
        {"rejection_class": "engineering", "rejection_code": "engineering.check_failed"},
        {"status": "succeeded", "exit_code": 0},
    ),
    "infrastructure_error": (
        {"rejection_class": "infrastructure", "rejection_code": "infrastructure.tool_error"},
        {"status": "failed", "exit_code": 1},
    ),
    "timed_out": (
        {"rejection_class": "infrastructure", "rejection_code": "infrastructure.step_timeout"},
        {"status": "timed_out", "exit_code": None},
    ),
    "cancelled": ({}, {"status": "cancelled", "exit_code": None}),
}


@pytest.mark.parametrize("outcome", sorted(BASELINE_ENDINGS))
def test_12_a_result_without_a_request_is_a_baseline_result(example, outcome):
    members, execution = BASELINE_ENDINGS[outcome]
    result = {**example("result-baseline"), "outcome": outcome, "execution": execution, **members}
    assert check_record(result) == []
    assert check_record({**result, "origin": "proposal"}) != [], "a proposal's result names it"
    assert check_record({**result, "request": "req-01"}) != []
    assert check_record({**result, "idempotency_key": "k"}) != []


@pytest.mark.parametrize(
    "outcome", ["improved", "neutral", "regressed", "pruned", "read", "stopped", "abstained"]
)
def test_12_no_other_outcome_can_claim_to_be_a_baseline(example, outcome):
    result = {**example("result-baseline"), "outcome": outcome}
    assert check_record(result) != []


def test_12_every_result_of_a_proposal_names_its_request(example):
    for name in ("result-improved", "result-regressed", "result-rejected-format"):
        result = example(name)
        assert result["origin"] == "proposal" and check_record(result) == []
        del result["request"]
        assert check_record(result) != [], name
    for name in ("result-policy-timeout", "result-step-timeout"):
        result = example(name)
        del result["request"]
        assert check_record(result) != [], name


def test_12_the_engine_states_the_origin_of_every_result(tmp_path):
    flaky = {"attempt": "var.1", "kind": "fail", "transient": False}
    run = campaign(tmp_path, [READ, variant(0.6), STOP], sim(flaky))
    run.run()
    for result in run.results():
        baseline = result["attempt"].startswith("base.")
        assert result["origin"] == ("baseline" if baseline else "proposal")
        assert ("request" in result) is not baseline
    failed = campaign(tmp_path / "b", settings=sim({"attempt": "base.0", "kind": "fail"}))
    failed.run()
    (only,) = failed.results()
    assert only["origin"] == "baseline" and only["outcome"] == "infrastructure_error"
    assert "request" not in only and "idempotency_key" not in only


# == 13 == a proposal is decided the same live and after a restart ==========


def choice_campaign(tmp_path, value, crash_at=None):
    changes = {"task/limits": QUICK}
    steps = [{"action": variant(value, "cts.buffers")}, {"action": STOP}]

    def build(root):
        record = manifest(**changes)
        record["platform"]["knobs"].append(
            {"name": "cts.buffers", "type": "choice", "values": [1, 2, 4]}
        )
        record["task"]["allowed_edits"]["knobs"].append("cts.buffers")
        assert check_record(record, "pilot.campaign/v1") == []
        return Campaign(root, record, fault(root / "scripts", steps), OPTIMUM)

    run = build(tmp_path)
    if crash_at is None:
        run.run()
    else:
        at = run_kinds_index(build(tmp_path / "probe"), "proposal")
        assert crash(run, at, crash_at) == "proposal"
        resume(run)
    return run


def run_kinds_index(probe, kind):
    probe.run()
    return probe.kinds().index(kind)


@pytest.mark.parametrize(
    ("value", "accepted"), [(1.0, True), (2, True), (3.0, False), (1.5, False)]
)
def test_13_a_numeric_choice_is_decided_alike_live_and_after_a_restart(tmp_path, value, accepted):
    live = choice_campaign(tmp_path / "live", value)
    restored = choice_campaign(tmp_path / "restored", value, crash_at="after")
    for run in (live, restored):
        first = [code for code in run.rejection_codes() if code.startswith("policy.")][:1]
        assert first == ([] if accepted else ["policy.value_out_of_bounds"])
        assert ("var.1" in started(run)) is accepted
    if accepted:
        configs = [run.of("reservation")[1]["payload"]["config"] for run in (live, restored)]
        assert configs[0] == configs[1] == {"cts.buffers": int(value)}


def test_13_a_choice_compares_numbers_by_value_and_nothing_else_loosely():
    numbers = {"type": "choice", "values": [1, 2.5]}
    assert value_allowed(numbers, 1) and value_allowed(numbers, 1.0)
    assert value_allowed(numbers, 2.5) and not value_allowed(numbers, 2)
    assert not value_allowed(numbers, True) and not value_allowed(numbers, "1")
    words = {"type": "choice", "values": ["area", "1"]}
    assert value_allowed(words, "1") and not value_allowed(words, 1)
    assert not value_allowed({"type": "choice", "values": [True]}, 1)


# == 14 == closing a session leaves nothing running =========================

HELPER_POLICY = """
import json, subprocess, sys
mode = sys.argv[1]
helper = subprocess.Popen(["sleep", "300"])  # inherits the policy's output pipe
with open("helper.pid", "w") as out:
    out.write(str(helper.pid))
for raw in sys.stdin:
    message = json.loads(raw)
    if message["schema"] == "pilot.hello/v1":
        ready = {"schema": "pilot.ready/v1", "campaign": message["campaign"],
                 "protocol": "pilot.policy/v1", "policy": {"name": "helper", "build": "0"}}
        print(json.dumps(ready), flush=True)
        if mode == "flood":
            for _ in range(FLOOD):
                print("{}", flush=True)
        if mode == "exit":
            sys.exit(0)
    elif message["schema"] == "pilot.close/v1":
        sys.exit(0)
""".replace("FLOOD", str(BACKLOG * 4))


def gone(pid, wait=5.0):
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


@pytest.mark.parametrize("mode", ["close", "exit", "flood"])
def test_14_closing_a_session_ends_its_helpers_and_its_reader_threads(tmp_path, mode):
    script = tmp_path / "helper_policy.py"
    script.write_text(HELPER_POLICY)
    session = PolicySession([sys.executable, str(script), mode], tmp_path / "work", 65536)
    session.start()
    session.handshake(hello(), 10.0)
    helper = int((tmp_path / "work" / "helper.pid").read_text())
    if mode == "exit":
        deadline = time.monotonic() + 5.0
        while session._process.returncode is None and time.monotonic() < deadline:
            time.sleep(0.05)
            session._wait_leader(0.0)
    if mode == "flood":
        time.sleep(0.5)  # let the reader fill the queue and block on it
    closing_record = {"schema": "pilot.close/v1", "campaign": "conformance", "reason": "completed"}
    code = session.close(None if mode == "exit" else closing_record)
    assert code == 0
    assert gone(helper), "a helper the policy started outlived the session"
    assert not session.alive, "a reader thread outlived the session"


def test_14_a_kill_after_the_policy_exited_still_ends_its_helper(tmp_path):
    script = tmp_path / "helper_policy.py"
    script.write_text(HELPER_POLICY)
    session = PolicySession([sys.executable, str(script), "exit"], tmp_path / "work", 65536)
    session.start()
    session.handshake(hello(), 10.0)
    helper = int((tmp_path / "work" / "helper.pid").read_text())
    deadline = time.monotonic() + 5.0
    while session.returncode is None and time.monotonic() < deadline:
        time.sleep(0.05)
    assert session.returncode == 0
    assert gone(helper), "observing the exit is enough to end what the policy left behind"
    session.kill()
    session.close()
    assert not session.alive


# == 15 == an answer about another job says nothing about this one ==========


@pytest.mark.parametrize("where", ["submit", "poll"])
def test_15_a_response_naming_another_job_is_quarantined_not_graded(tmp_path, where):
    foreign = {"attempt": "var.1", "kind": "wrong_identity", "where": where}
    run = campaign(tmp_path, settings=sim(foreign))
    state = run.run()
    found = run.of("reconciliation")[0]["payload"]
    assert (found["finding"], found["reason"]) == ("quarantined", "lease_mismatch")
    assert found["job"] == "job-of-another-attempt", "what was found is kept as a finding"
    assert not run.of("visible_grade"), "its report never reaches the grade"
    completion = completion_of(run, "var.1")["payload"]
    assert completion["status"] == "quarantined"
    assert completion.get("job") != "job-of-another-attempt"
    result = result_of(run, "var.1")
    assert result["outcome"] == "infrastructure_error" and result["measurements"] == []
    assert result["execution"] == {"status": "quarantined", "exit_code": None}
    assert result["costs"]["trials"] == 1 and result["costs"]["wall_seconds"] is None
    assert "var.1.r1" not in state.attempts, "and ambiguous work is never run again"
    assert state.nomination == {"attempt": "base.0", "reason": "stopped", "improved": False}
    check_invariants(run)


def test_15_a_foreign_answer_at_reattachment_is_quarantined(tmp_path):
    foreign = {"attempt": "var.1", "kind": "wrong_identity", "where": "lookup"}
    run = interrupted(tmp_path, "dispatch", 1, "after", settings={**SLOW, "faults": [foreign]})
    state = resume(run)
    assert run.of("reconciliation")[0]["payload"]["reason"] == "lease_mismatch"
    assert state.attempts["var.1"].status == "quarantined" and state.incumbent != "var.1"
    assert not [e for e in run.of("visible_grade") if e["attempt"] == "var.1"]
    check_invariants(run)


def test_15_a_foreign_answer_to_a_cancellation_is_quarantined(tmp_path):
    foreign = {"attempt": "var.1", "kind": "wrong_identity", "where": "cancel", "hang": True}
    run = campaign(tmp_path, settings=sim(foreign), **SHORT_STEP)
    state = run.run()
    assert run.of("reconciliation")[0]["payload"]["reason"] == "lease_mismatch"
    assert state.attempts["var.1"].status == "quarantined"
    check_invariants(run)


def garbled(**changes):
    class Garbled(SimWorker):
        def poll(self, job):
            status = super().poll(job)
            if status.state == "succeeded" and "var.1" in json.dumps(status.report):
                return dataclasses.replace(status, **changes)
            return status

    return Garbled


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"job": "not an identifier!"}, "malformed_status"),
        ({"spec": "sha256:short"}, "malformed_status"),
        ({"costs": None}, "malformed_status"),
        ({"state": "exploded"}, "unknown_state"),
        ({"spec": "sha256:" + "0" * 64}, "spec_mismatch"),
        ({"job": "job-x"}, "job_mismatch"),
    ],
)
def test_15_a_malformed_or_mismatched_status_is_quarantined(tmp_path, changes, reason):
    run = campaign(tmp_path)
    run.worker = garbled(**changes)(run.root / "worker", run.record, run.sim)
    state = run.run()
    found = run.of("reconciliation")[0]["payload"]
    assert (found["finding"], found["reason"]) == ("quarantined", reason)
    assert found.get("job") in (None, "job-x", completion_of(run, "var.1")["payload"]["job"])
    assert state.incumbent == "base.0" and not run.of("visible_grade")
    check_invariants(run)


def test_15_replay_refuses_a_completion_of_another_job(tmp_path):
    run = campaign(tmp_path)
    run.run()
    events = copy.deepcopy(run.events())
    done = next(e for e in events if e["kind"] == "completion" and e.get("attempt") == "var.1")
    done["payload"]["job"] = "job-of-another-attempt"
    with pytest.raises(LedgerError, match="other than the one dispatched"):
        replay(events)


def test_15_identity_is_checked_member_by_member():
    spec = "sha256:" + "a" * 64
    good = JobStatus(job="job-1", lease="lease-1", spec=spec, state="running")
    assert identity_problem(good, "lease-1", spec, None) is None
    assert identity_problem(good, "lease-1", spec, "job-1") is None
    assert identity_problem(good, "lease-2", spec, "job-1") == "lease_mismatch"
    assert identity_problem(good, "lease-1", "sha256:" + "b" * 64, "job-1") == "spec_mismatch"
    assert identity_problem(good, "lease-1", spec, "job-2") == "job_mismatch"
    assert identity_problem({"job": "job-1"}, "lease-1", spec, None) == "malformed_status"
    assert identity_problem(None, "lease-1", spec, None) == "malformed_status"
