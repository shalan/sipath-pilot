# SPDX-License-Identifier: Apache-2.0
"""Regression tests for the findings of the post-merge retest of PR A1 and PR A2.

One section per issue, numbered as the issue is. Each pins the behaviour the
merged commit (0768c87) got wrong, with the reproduction of the issue as its
first case, and where the finding is about a restart, at the interruption it
names.

The sections after 25 come from the review of those fixes: one per finding of
its first round (R1-01 to R1-04), and one for each of the two issues that
review opened (32 and 33).
"""

from __future__ import annotations

import itertools
import json
import math
import subprocess
import sys
from dataclasses import replace

import pytest

from conftest import ROOT
from pilot.contracts import check_record, qualify_verdict
from pilot.controller.grade import failed_checks, qualifies, unmeasured
from pilot.controller.state import LedgerError, replay
from pilot.workers.base import JobStatus, LeaseConflict, WorkerError, exit_kind, identity_problem
from pilot.workers.sim import SimWorker
from support.harness import check_invariants, variant
from support.harness import fault as fault_policy
from test_engine_review_findings import (
    QUICK,
    READ,
    SHORT_STEP,
    STOP,
    campaign,
    completion_of,
    interrupted,
    job_of,
    result_of,
    sim,
    started,
)
from test_recovery import crash, resume

VALID = ROOT / "schemas" / "examples" / "valid"


def load(name: str) -> dict:
    return json.loads((VALID / f"{name}.json").read_text(encoding="utf-8"))


def found(record: dict) -> set[tuple[str, str]]:
    return {(issue.code, issue.pointer) for issue in check_record(record)}


# == 16 == a recorded quarantine is final across restarts ===================================

TWO_TRIALS = {"task/budgets/max_trials": 2}


def quarantining(where: str) -> dict:
    fault = {"attempt": "var.1", "kind": "wrong_identity", "where": where}
    return {"settings": sim(fault, duration_polls=3), **TWO_TRIALS}


def until_the_job_runs(path, where: str):
    """A campaign whose controller died once the job of ``var.1`` was dispatched."""
    run = interrupted(path, "dispatch", 1, "after", **quarantining(where))
    run.cancel = where == "cancel"
    run.worker = run.new_worker()
    return run


def uninterrupted(path, where: str):
    """The campaign in which the quarantine and its completion were written together."""
    if where in ("submit", "poll"):
        run = campaign(path, **quarantining(where))
        run.run()
    else:
        run = until_the_job_runs(path, where)
        run.run()
    return run


def paused(path, where: str):
    """The same campaign, its controller dead right after it recorded the quarantine."""
    if where in ("submit", "poll"):
        run = interrupted(path, "reconciliation", 0, "after", **quarantining(where))
    else:
        run = until_the_job_runs(path, where)
        # lookup: preflight, then the finding. cancel: preflight, the job found
        # running, the stop requested, then the finding in the answer to it.
        offset = 1 if where == "lookup" else 3
        assert crash(run, run.state().count + offset, "after") == "reconciliation"
    assert run.events()[-1]["payload"]["finding"] == "quarantined"
    return run


@pytest.mark.parametrize("where", ["submit", "poll", "lookup", "cancel"])
def test_16_a_quarantine_interrupted_before_its_completion_stays_a_quarantine(tmp_path, where):
    """The decision is in the ledger. A later, well-formed answer must not undo it."""
    control = uninterrupted(tmp_path / "control", where)
    run = paused(tmp_path / "paused", where)
    pending = run.state().attempts["var.1"]
    assert pending.quarantined is not None
    assert pending.in_flight, "the quarantine was decided and not yet completed"

    # The next process sees a worker that answers correctly, and no stop signal.
    run.sim = {**run.sim, "faults": []}
    run.cancel = False
    state = resume(run)

    findings = [e["payload"]["finding"] for e in run.of("reconciliation")]
    assert findings.count("quarantined") == 1, "the decision is recorded exactly once"
    assert findings[-1] == "quarantined", "and nothing was reconciled after it"
    assert len([e for e in run.of("completion") if e.get("attempt") == "var.1"]) == 1
    completion = completion_of(run, "var.1")
    assert completion["payload"]["status"] == "quarantined"
    assert completion["charge"]["trials"] == 1
    result = result_of(run, "var.1")
    assert result["outcome"] == "infrastructure_error"
    assert result["execution"] == {"status": "quarantined", "exit_code": None}
    assert result["measurements"] == []
    assert not run.of("visible_grade"), "quarantined work is never graded"
    assert not [e for e in run.of("reservation") if e["payload"].get("retry_of") == "var.1"]
    assert state.nomination == control.state().nomination
    assert state.nomination["attempt"] == "base.0"
    assert state.charged["trials"] == control.state().charged["trials"] == 2
    check_invariants(run)


def test_16_the_reproduction_of_the_issue(tmp_path):
    options = quarantining("submit")
    control = campaign(tmp_path / "control", **options).run()
    run = interrupted(tmp_path / "paused", "reconciliation", 0, "after", **options)
    assert run.of("reconciliation")[0]["payload"]["finding"] == "quarantined"
    state = resume(run)
    assert state.nomination == control.nomination
    assert [e["payload"]["finding"] for e in run.of("reconciliation")] == ["quarantined"]
    assert result_of(run, "var.1")["outcome"] == "infrastructure_error"
    # The worker was not asked again about work that was already set aside.
    assert state.charged["trials"] == 2


def test_16_replay_refuses_a_ledger_that_revives_quarantined_work(tmp_path):
    run = interrupted(tmp_path, "reconciliation", 0, "after", **quarantining("submit"))
    events = run.events()
    quarantine = events[-1]
    assert quarantine["payload"]["finding"] == "quarantined"

    def after(kind: str, payload: dict, **members) -> list[dict]:
        event = {**quarantine, "sequence": len(events), "kind": kind, "payload": payload, **members}
        return [*events, event]

    lease = quarantine["payload"]["lease"]
    with pytest.raises(LedgerError, match="already quarantined"):
        replay(after("reconciliation", {"finding": "reattached", "lease": lease, "job": "job-1"}))
    with pytest.raises(LedgerError, match="was quarantined"):
        replay(after("dispatch", {"lease": lease, "job": "job-1"}))
    with pytest.raises(LedgerError, match="exactly when it was decided"):
        replay(
            after(
                "completion",
                {"status": "succeeded", "job": "job-1", "report": "sha256:" + "0" * 64},
                charge={"trials": 1},
            )
        )


class Refusing(SimWorker):
    """A worker that holds the lease of ``var.1`` for other work."""

    def submit(self, lease, spec):
        if spec.attempt == "var.1":
            raise LeaseConflict(lease)
        return super().submit(lease, spec)


def refused(tmp_path):
    run = campaign(tmp_path, **TWO_TRIALS)
    run.worker = Refusing(run.root / "worker", run.record, run.sim)
    return run


def test_16_a_refused_lease_started_nothing_and_says_so_after_a_restart(tmp_path):
    """The one quarantine that charges no trial keeps charging none when completed later."""
    control = refused(tmp_path / "control")
    control.run()
    assert [e["payload"].get("reason") for e in control.of("reconciliation")] == ["lease_refused"]
    assert completion_of(control, "var.1")["charge"]["trials"] == 0
    assert result_of(control, "var.1")["execution"]["status"] == "quarantined"
    assert started(control) == ["base.0"]

    run = refused(tmp_path / "paused")
    assert crash(run, control.kinds().index("reconciliation"), "after") == "reconciliation"
    # The next process has a worker that would accept the submission. It is not asked.
    resume(run)
    assert completion_of(run, "var.1")["charge"]["trials"] == 0
    assert result_of(run, "var.1")["execution"]["status"] == "quarantined"
    assert "var.1" not in started(run)
    assert [e["payload"].get("reason") for e in run.of("reconciliation")] == ["lease_refused"]
    check_invariants(run)


# == 17 == an operator stop holds for the whole episode =====================================


def stopped_then_restarted(tmp_path, at: int):
    """A campaign whose operator stop reached the ledger, restarted without the signal."""
    run = interrupted(tmp_path, "reservation", 1, "after")
    run.cancel = True
    run.worker = run.new_worker()
    kind = crash(run, run.state().count + at, "after")
    run.cancel = False  # the signal is gone; the record of it is not
    return run, kind


def test_17_a_recorded_stop_starts_nothing_after_a_restart_without_the_signal(tmp_path):
    run, kind = stopped_then_restarted(tmp_path, 2)
    assert kind == "cancellation"
    assert run.state().operator_stop
    state = resume(run)
    assert started(run) == ["base.0"], "the baseline is the only job that ever ran"
    assert [e["attempt"] for e in run.of("dispatch")] == ["base.0"]
    assert state.charged["trials"] == 1
    assert state.nomination == {"attempt": "base.0", "reason": "cancelled", "improved": False}
    assert len(run.of("observation")) == 1, "the policy was not asked again"
    check_invariants(run)


def test_17_a_stop_interrupted_after_its_completion_still_ends_the_episode(tmp_path):
    run, kind = stopped_then_restarted(tmp_path, 3)
    assert kind == "completion"
    assert result_of(run, "var.1")["outcome"] == "cancelled"
    state = resume(run)
    assert started(run) == ["base.0"]
    assert state.nomination == {"attempt": "base.0", "reason": "cancelled", "improved": False}
    assert len(run.of("observation")) == 1
    check_invariants(run)


def test_17_a_job_stopped_by_the_operator_ends_the_episode_after_a_restart(tmp_path):
    """The stop of a running job is the same stop: nothing follows it but the nomination."""
    settings = sim({"attempt": "var.1", "kind": "hang"})
    run = interrupted(tmp_path, "dispatch", 1, "after", settings=settings)
    run.cancel = True
    run.worker = run.new_worker()
    assert crash(run, run.state().count + 2, "after") == "cancellation"
    assert run.of("cancellation")[0]["payload"]["reason"] == "operator"
    run.cancel = False
    state = resume(run)
    assert started(run) == ["base.0", "var.1"]
    assert result_of(run, "var.1")["outcome"] == "cancelled"
    assert state.nomination == {"attempt": "base.0", "reason": "cancelled", "improved": False}
    assert len(run.of("observation")) == 1
    check_invariants(run)


def test_17_a_signal_that_never_reached_the_ledger_stops_nothing(tmp_path):
    """Only a recorded stop is part of the campaign. One that was never written is not."""
    run = interrupted(tmp_path, "reservation", 1, "after")
    run.cancel = True
    run.worker = run.new_worker()
    assert crash(run, run.state().count + 1, "after") == "reconciliation"
    assert not run.state().operator_stop
    run.cancel = False
    state = resume(run)
    assert state.nomination["reason"] == "stopped"
    assert state.nomination["attempt"] == "var.1"


def test_17_a_step_deadline_is_not_an_operator_stop(tmp_path):
    settings = sim({"attempt": "var.1", "kind": "hang"})
    run = campaign(tmp_path, settings=settings, **SHORT_STEP)
    state = run.run()
    assert [e["payload"]["reason"] for e in run.of("cancellation")] == ["deadline"]
    assert not state.operator_stop
    assert result_of(run, "var.1")["outcome"] == "timed_out"
    # The episode went on: the policy was asked again and stopped it itself.
    assert len(run.of("observation")) == 2
    assert state.nomination["reason"] == "stopped"


def test_17_replay_refuses_work_after_a_recorded_operator_stop(tmp_path):
    run, _ = stopped_then_restarted(tmp_path, 3)
    events = run.events()
    reservation = next(e for e in events if e["kind"] == "reservation" and e["attempt"] == "var.1")
    again = {**reservation, "sequence": len(events), "attempt": "var.2"}
    with pytest.raises(LedgerError, match="after the operator stopped"):
        replay([*events, again])
    observation = next(e for e in events if e["kind"] == "observation")
    asked = {**observation, "sequence": len(events), "request": "req-0002"}
    with pytest.raises(LedgerError, match="after the operator stopped"):
        replay([*events, asked])


def test_17_a_ledger_of_another_revision_is_refused_for_its_revision(tmp_path, monkeypatch):
    """The rules above bind ledgers of this revision. An older one is refused as older.

    Replay holds a ledger to this build's rules, so the revision is compared
    first. Otherwise a campaign written before a rule existed would be
    reported as breaking it, and never as what it is.
    """
    from pilot.controller import engine

    run = campaign(tmp_path)
    run.run()
    other = {"revision": 4, "digest": "sha256:" + "4" * 64}
    monkeypatch.setattr(engine, "contract_identity", lambda: other)

    def never(events):
        raise AssertionError("the ledger was replayed before its revision was compared")

    monkeypatch.setattr(engine, "replay", never)
    with pytest.raises(engine.EngineError, match="written under contract revision"):
        run.run()


# == 18 == an exit status that is reported is evidence ======================================


@pytest.mark.parametrize(
    ("code", "kind"),
    [
        (None, "absent"),
        (0, "clean"),
        (1, "error"),
        (255, "error"),
        (-9, "signal"),
        (-64, "signal"),
        (-65, "malformed"),
        (256, "malformed"),
        (True, "malformed"),
        (0.0, "malformed"),
        ("0", "malformed"),
    ],
)
def test_18_an_exit_status_is_classified_before_it_is_normalised(code, kind):
    assert exit_kind(code) == kind
    status = JobStatus(
        job="job-1", lease="lease-1", spec="sha256:" + "a" * 64, state="succeeded", exit_code=code
    )
    problem = identity_problem(status, "lease-1", "sha256:" + "a" * 64, "job-1")
    assert problem == ("malformed_status" if kind == "malformed" else None)


@pytest.mark.parametrize(
    ("code", "execution", "wins"),
    [
        (None, {"status": "succeeded", "exit_code": None}, True),
        (0, {"status": "succeeded", "exit_code": 0}, True),
        (1, {"status": "failed", "exit_code": 1}, False),
        (-9, {"status": "failed", "exit_code": None}, False),
        (256, {"status": "quarantined", "exit_code": None}, False),
    ],
)
def test_18_a_success_with_a_bad_exit_status_is_not_graded(tmp_path, code, execution, wins):
    settings = sim({"kind": "bad_exit", "attempt": "var.1", "exit_code": code})
    run = campaign(tmp_path, settings=settings)
    state = run.run()
    result = result_of(run, "var.1")
    assert result["execution"] == execution
    assert (state.nomination["attempt"] == "var.1") is wins
    if wins:
        assert result["outcome"] == "improved"
    else:
        assert result["outcome"] == "infrastructure_error"
        assert not run.of("visible_grade"), "a bad exit never reaches visible grading"
        if code == 256:
            assert [e["payload"]["reason"] for e in run.of("reconciliation")] == [
                "malformed_status"
            ]
    check_invariants(run)


@pytest.mark.parametrize("code", [256, -65, "1", 1.5])
def test_18_the_exit_status_of_a_job_that_did_not_succeed_decides_nothing(tmp_path, code):
    """A failed job is a failed job. What it says its exit status was does not set it aside."""
    for state in ("failed", "cancelled", "running"):
        status = JobStatus(
            job="job-1", lease="lease-1", spec="sha256:" + "a" * 64, state=state, exit_code=code
        )
        assert identity_problem(status, "lease-1", "sha256:" + "a" * 64, "job-1") is None
    fault = {"kind": "fail", "attempt": "var.1", "transient": True, "exit_code": code}
    run = campaign(tmp_path, settings=sim(fault))
    state = run.run()
    assert not run.of("reconciliation"), "nothing was quarantined"
    result = result_of(run, "var.1")
    assert result["execution"] == {"status": "failed", "exit_code": None}
    assert result["rejection_code"] == "infrastructure.tool_error"
    retries = [e for e in run.of("reservation") if e["payload"].get("retry_of") == "var.1"]
    assert len(retries) == 1, "the transient failure got its one retry"
    assert state.nomination is not None
    check_invariants(run)


@pytest.mark.parametrize("code", [-9, 256])
def test_18_a_bad_exit_stays_ungraded_after_a_restart(tmp_path, code):
    settings = sim({"kind": "bad_exit", "attempt": "var.1", "exit_code": code})
    run = interrupted(tmp_path, "dispatch", 1, "after", settings=settings)
    state = resume(run)
    assert result_of(run, "var.1")["outcome"] == "infrastructure_error"
    assert not [e for e in run.of("visible_grade") if e["attempt"] == "var.1"]
    assert not [e for e in run.of("reservation") if e["payload"].get("retry_of") == "var.1"]
    # The restarted policy proposed again, and that job is another attempt.
    assert state.nomination["attempt"] != "var.1"
    check_invariants(run)


# == 19 == one metric missing in two conditions is one blocker ===============================

TWO_MODES = [dict(metric="energy_per_op", unit="pJ", mode=mode) for mode in ("func", "scan")]
IN_TWO_MODES = {
    "task/constraints/modes": ["func", "scan"],
    "measurement/objective/costs": TWO_MODES,
}


def test_19_blockers_are_named_once(tmp_path):
    record = campaign(tmp_path, **IN_TWO_MODES).record
    objective, task = record["measurement"]["objective"], record["task"]
    report = {"checks": [], "measurements": []}
    assert unmeasured(objective, report) == ("energy_per_op",)
    blockers = qualifies(task, objective, report)
    assert len(blockers) == len(set(blockers))
    assert blockers.count("objective.energy_per_op") == 1
    doubled = {**task, "checks": [*task["checks"], *task["checks"]]}
    assert len(failed_checks(doubled, report)) == len(set(failed_checks(doubled, report)))


def test_19_a_check_and_a_missing_metric_of_one_name_are_one_blocker(tmp_path):
    """Found in the author's review of the fix: the two lists were each unique, their sum not."""
    record = campaign(tmp_path / "probe").record
    named = {"name": "objective.effective_period", "required": True}
    checks = [*record["task"]["checks"], {**record["task"]["checks"][0], **named}]
    empty = {"measurements": [], "checks": []}
    settings = sim({"attempt": "var.1", "kind": "patch_report", "patch": empty})
    run = campaign(tmp_path / "run", settings=settings, **{"task/checks": checks})
    assert check_record(run.record) == []
    blockers = qualifies(run.record["task"], run.record["measurement"]["objective"], empty)
    assert blockers.count("objective.effective_period") == 1
    assert len(blockers) == len(set(blockers))
    state = run.run()
    grade = next(e for e in run.of("visible_grade") if e["attempt"] == "var.1")["payload"]
    assert grade["outcome"] == "check_failed"
    assert grade["failed_checks"].count("objective.effective_period") == 1
    assert resume(run).nomination == state.nomination
    check_invariants(run)


def test_19_a_metric_whose_blocker_could_not_be_named_is_refused_at_validation(tmp_path):
    """``objective.<metric>`` is an identifier. A metric too long for that never gets to run."""
    for length, accepted in ((118, True), (119, False)):
        record = campaign(tmp_path / str(length)).record
        name = "m" * length
        record["measurement"]["objective"]["costs"][1]["metric"] = name
        record["measurement"]["resolution"][name] = 0.01
        codes = {(issue.code, issue.pointer) for issue in check_record(record)}
        wanted = ("semantic.cost_name_too_long", "/measurement/objective/costs/1/metric")
        assert (wanted not in codes) is accepted
        assert (codes == set()) is accepted


def test_19_a_baseline_without_either_condition_is_unqualified_and_the_campaign_ends(tmp_path):
    run = campaign(tmp_path, **IN_TWO_MODES)
    assert check_record(run.record) == []
    state = run.run()
    assert state.nomination == {
        "attempt": None,
        "reason": "unqualified_baseline",
        "improved": False,
    }
    baseline = run.of("baseline")[0]["payload"]
    assert baseline["eligible"] is False
    assert baseline["failed_checks"].count("objective.energy_per_op") == 1
    assert result_of(run, "base.0")["outcome"] == "check_failed"
    jobs = len(run.jobs())
    assert resume(run).nomination == state.nomination
    assert len(run.jobs()) == jobs, "reopening dispatched nothing again"
    check_invariants(run)


def test_19_a_variant_missing_both_conditions_gets_a_failed_grade(tmp_path):
    both = [
        {"name": "energy_per_op", "value": 4.0, "unit": "pJ", "mode": mode}
        for mode in ("func", "scan")
    ]
    settings = sim(
        {"attempt": "base.0", "kind": "patch_report", "patch": {"measurements": both}},
        {"attempt": "var.1", "kind": "patch_report", "patch": {"measurements": []}},
    )
    run = campaign(tmp_path, settings=settings, **IN_TWO_MODES)
    state = run.run()
    assert run.of("baseline")[0]["payload"]["eligible"] is True
    grade = run.of("visible_grade")[0]["payload"]
    assert grade["outcome"] == "check_failed"
    assert grade["failed_checks"].count("objective.energy_per_op") == 1
    assert state.nomination["attempt"] == "base.0"
    jobs = len(run.jobs())
    assert resume(run).nomination == state.nomination
    assert len(run.jobs()) == jobs
    check_invariants(run)


# == 20 == a failed job settles, whatever code the worker gave ================================


@pytest.mark.parametrize("attempt", ["base.0", "var.1"])
@pytest.mark.parametrize(
    ("code", "outcome", "recorded", "status"),
    [
        (
            "infrastructure.tool_error",
            "infrastructure_error",
            "infrastructure.tool_error",
            "failed",
        ),
        (
            "infrastructure.worker_lost",
            "infrastructure_error",
            "infrastructure.worker_lost",
            "lost",
        ),
        ("infrastructure.step_timeout", "timed_out", "infrastructure.step_timeout", "timed_out"),
        ("infrastructure.other", "infrastructure_error", "infrastructure.tool_error", "failed"),
        ("engineering.check_failed", "infrastructure_error", "infrastructure.tool_error", "failed"),
        ("not a code", "infrastructure_error", "infrastructure.tool_error", "failed"),
        (None, "infrastructure_error", "infrastructure.tool_error", "failed"),
    ],
)
def test_20_a_failed_job_settles_under_a_code_a_result_can_state(
    tmp_path, attempt, code, outcome, recorded, status
):
    run = campaign(tmp_path, settings=sim({"kind": "fail", "attempt": attempt, "code": code}))
    state = run.run()
    result = result_of(run, attempt)
    assert (result["outcome"], result["rejection_code"]) == (outcome, recorded)
    assert result["execution"]["status"] == status
    assert check_record(result) == []
    assert completion_of(run, attempt)["charge"]["trials"] == 1
    assert state.nomination is not None
    # Reopening a settled campaign changes nothing, however often.
    events, jobs = len(run.events()), len(run.jobs())
    for _ in range(2):
        assert resume(run).nomination == state.nomination
    assert (len(run.events()), len(run.jobs())) == (events, jobs)
    check_invariants(run)


def test_20_an_unknown_code_keeps_what_the_worker_said_about_a_retry(tmp_path):
    fault = {"kind": "fail", "attempt": "var.1", "code": "infrastructure.other", "transient": True}
    run = campaign(tmp_path, settings=sim(fault))
    state = run.run()
    retries = [e for e in run.of("reservation") if e["payload"].get("retry_of") == "var.1"]
    assert len(retries) == 1, "a transient failure is retried once, whatever its code"
    for result in run.results():
        assert check_record(result) == []
    assert result_of(run, "var.1")["rejection_code"] == "infrastructure.tool_error"
    assert state.nomination is not None
    assert resume(run).nomination == state.nomination
    check_invariants(run)


def test_20_a_worker_side_timeout_is_not_retried(tmp_path):
    settings = sim(
        {
            "kind": "fail",
            "attempt": "var.1",
            "code": "infrastructure.step_timeout",
            "transient": True,
        }
    )
    run = campaign(tmp_path, settings=settings)
    run.run()
    assert not [e for e in run.of("reservation") if e["payload"].get("retry_of")]
    assert completion_of(run, "var.1")["payload"]["status"] == "timed_out"


# == 21 == a request that replaces an unanswered one delivers the same read ===================

READ_THEN_VARIANT = [READ, variant(0.6), STOP]


def reads_of(run) -> list[tuple[str, str | None, dict | None]]:
    return [
        (event["request"], event["payload"].get("reissue_of"), observation.get("read"))
        for observation, event in zip(run.observations(), run.of("observation"), strict=True)
    ]


class Counting(SimWorker):
    """A worker that counts how often a report is fetched from it."""

    fetched = 0

    def read(self, attempt, target):
        type(self).fetched += 1
        return super().read(attempt, target)


def test_21_the_replacement_of_an_unanswered_request_carries_its_read(tmp_path):
    run = interrupted(tmp_path, "observation", 1, "after", steps=[READ, STOP, STOP])
    Counting.fetched = 0
    run.worker = Counting(run.root / "worker", run.record, run.sim)
    assert crash(run, run.state().count + 2, "after") == "observation"
    assert Counting.fetched == 0, "the stored text is delivered; the report is not fetched again"
    first, unanswered, replacement = reads_of(run)
    assert first[2] is None
    assert unanswered[2] == {
        "target": READ["target"],
        "content": f"simulated report {READ['target']} for base.0\n",
        "truncated": False,
    }
    assert replacement[1] == unanswered[0], "the replacement names the request it replaces"
    assert replacement[0] != unanswered[0], "under an identifier of its own"
    assert replacement[2] == unanswered[2], "the same target, text and truncation flag"
    old, new = run.observations()[1:]
    assert new["deadline"] > old["deadline"], "with a deadline of its own"
    assert new["remaining"]["turns"] == old["remaining"]["turns"] - 1, "and the budget as it is"
    assert new["last"]["outcome"] == "infrastructure_error"
    assert run.of("rejection")[0]["charge"] == {"turns": 1}, "the lost turn is still charged"
    resume(run)
    check_invariants(run)


def test_21_an_unrelated_later_request_does_not_repeat_the_read(tmp_path):
    run = interrupted(tmp_path, "observation", 1, "after", steps=READ_THEN_VARIANT)
    resume(run)
    rows = reads_of(run)
    # The restarted policy starts its script again: it reads, then proposes a
    # variant. The request after the variant's grade answers no read.
    kinds = [e["payload"]["kind"] for e in run.of("proposal")]
    after_variant = kinds.index("variant") + 1 + 1  # one request was never answered
    assert rows[after_variant][2] is None
    assert rows[after_variant][1] is None
    check_invariants(run)


def test_21_the_read_survives_repeated_interruptions(tmp_path):
    run = interrupted(tmp_path, "observation", 1, "after", steps=READ_THEN_VARIANT)
    # Die again right after the replacement was asked, and once more after the next.
    for _ in range(2):
        run.worker = run.new_worker()
        assert crash(run, run.state().count + 2, "after") == "observation"
    resume(run)
    rows = reads_of(run)
    assert rows[1][2] is not None
    for earlier, later in itertools.pairwise(rows[1:5]):
        assert later[1] == earlier[0]
        assert later[2] == rows[1][2]
    check_invariants(run)


def test_21_the_read_is_kept_with_the_request_that_delivers_it(tmp_path):
    run = interrupted(tmp_path, "observation", 1, "after", steps=READ_THEN_VARIANT)
    state = run.state()
    assert state.request is not None
    assert state.request.read is not None
    assert state.request.read["target"] == READ["target"]
    assert state.pending_read is None, "it is delivered once; the open request remembers it"


# == 22 == a dispatched proposal names its key ===============================================


def test_22_the_reproduction_of_the_issue():
    step = load("result-step-timeout")
    step.pop("idempotency_key")
    assert found(step) == {("required", "")}
    never_answered = load("result-policy-timeout")
    assert "idempotency_key" not in never_answered
    assert check_record(never_answered) == []


@pytest.mark.parametrize(
    ("status", "outcome", "code"),
    [
        ("timed_out", "timed_out", "infrastructure.step_timeout"),
        ("cancelled", "cancelled", None),
        ("failed", "infrastructure_error", "infrastructure.tool_error"),
        ("lost", "infrastructure_error", "infrastructure.worker_lost"),
        ("quarantined", "infrastructure_error", "infrastructure.worker_lost"),
    ],
)
def test_22_every_dispatched_proposal_needs_its_key(status, outcome, code):
    result = load("result-step-timeout")
    result.update(outcome=outcome, execution={"status": status, "exit_code": None})
    if code is None:
        result.pop("rejection_code", None)
        result.pop("rejection_class", None)
    else:
        result.update(rejection_code=code, rejection_class="infrastructure")
    assert check_record(result) == [], "with its key the record is valid"
    result.pop("idempotency_key")
    assert found(result) == {("required", "")}


def test_22_what_never_carried_out_a_proposal_stays_keyless():
    assert check_record(load("result-baseline")) == []
    assert "idempotency_key" not in load("result-baseline")
    assert check_record(load("result-rejected-format")) == []
    assert "idempotency_key" not in load("result-rejected-format")
    # A baseline job that failed is dispatched and is no proposal.
    failed = load("result-baseline")
    failed.update(
        outcome="infrastructure_error",
        rejection_class="infrastructure",
        rejection_code="infrastructure.tool_error",
        execution={"status": "failed", "exit_code": 1},
        measurements=[],
        artifacts=[],
    )
    assert check_record(failed) == []


def test_22_the_engine_writes_the_key_on_every_dispatched_proposal(tmp_path):
    for index, fault in enumerate(
        (
            {"kind": "fail", "attempt": "var.1", "code": "infrastructure.tool_error"},
            {"kind": "fail", "attempt": "var.1", "code": "infrastructure.step_timeout"},
            {"kind": "wrong_identity", "attempt": "var.1", "where": "poll"},
        )
    ):
        run = campaign(tmp_path / str(index), settings=sim(fault))
        run.run()
        result = result_of(run, "var.1")
        assert result["execution"]["status"] != "not_dispatched"
        assert result["idempotency_key"]


# == 23 == a gain is compared at its own scale ===============================================


def scored(baseline: float, candidate: float, gain: float) -> dict:
    verdict = load("verdict-ranked-l1")
    ratio = math.log(baseline) - math.log(candidate)
    for term in ("energy", "performance", "area"):
        verdict["score"][term].update(baseline=baseline, candidate=candidate, log_ratio=ratio)
    verdict["score"].update(log_gain=ratio, gain=gain)
    return verdict


def test_23_the_reproduction_of_the_issue():
    record = load("campaign")
    assert check_record(scored(1e-15, 1, 1e-15)) == []
    for reported in (5e-10, 1e-5):
        verdict = scored(1e-15, 1, reported)
        assert found(verdict) == {("semantic.score_arithmetic", "/score/gain")}
        assert [i.code for i in qualify_verdict(verdict, record)] == ["semantic.score_arithmetic"]


@pytest.mark.parametrize(
    ("baseline", "candidate"),
    [
        (1.0, 1.0),
        (1.0, 0.9),
        (0.9, 1.0),
        (812.5, 770.25),
        (1e-15, 1.0),
        (1.0, 1e15),
        (1e-300, 1.0),
        (1e-320, 1.0),
        (5e-324, 1.0),
        (1.0, 1e-15),
        (9007199254740991.0, 9007199254740991.0),
        (4503599627370496.0, 1.0),
        (1.0, 9007199254740991.0),
        (5e-324, 5e-324),
    ],
)
def test_23_the_correctly_rounded_gain_is_accepted_and_a_different_one_is_not(baseline, candidate):
    ratio = math.log(baseline) - math.log(candidate)
    gain = math.exp(ratio)
    assert gain > 0
    assert check_record(scored(baseline, candidate, gain)) == []
    # One part in a million is not rounding at any scale.
    for wrong in (gain * (1 + 1e-6), gain * (1 - 1e-6), gain * 2, gain / 2):
        if wrong == gain or wrong <= 0:
            continue  # below the normal range a relative step can be no step at all
        assert found(scored(baseline, candidate, wrong)) == {
            ("semantic.score_arithmetic", "/score/gain")
        }, (gain, wrong)


def test_23_rounding_in_the_last_places_is_still_accepted():
    gain = math.exp(math.log(812.5) - math.log(770.25))
    for nearly in (math.nextafter(gain, 0), math.nextafter(gain, 2), gain * (1 + 1e-12)):
        assert check_record(scored(812.5, 770.25, nearly)) == []
    # Just below the normal range a last place is still far below one part in a billion.
    low = math.exp(math.log(1e-310))
    for nearly in (math.nextafter(low, 0), math.nextafter(low, 1)):
        assert check_record(scored(1e-310, 1.0, nearly)) == []


def test_23_logarithms_keep_their_allowance_around_zero():
    verdict = scored(1.0, 1.0, 1.0)
    verdict["score"]["energy"]["log_ratio"] = 1e-12
    assert check_record(verdict) == []


# == 24 == a model-backed reply says what its sampling was ===================================


def model_backed() -> dict:
    result = load("result-improved")
    result["revisions"]["model"] = "example-model"
    result["costs"].update(tokens_in=20, tokens_out=11)
    return result


def test_24_the_reproduction_of_the_issue():
    assert check_record(load("result-improved")) == [], "a model-free record needs no sampling"
    result = model_backed()
    assert found(result) == {("required", "")}
    result["sampling"] = {"constrained": None}
    assert check_record(result) == []


@pytest.mark.parametrize("constrained", [True, False, None])
def test_24_each_of_the_three_states_is_a_statement(constrained):
    result = model_backed()
    result["sampling"] = {"constrained": constrained}
    assert check_record(result) == []


@pytest.mark.parametrize("sampling", [{}, {"settings": {"temperature": 0}}, None, "unknown"])
def test_24_sampling_without_the_constrained_state_is_refused(sampling):
    result = model_backed()
    result["sampling"] = sampling
    assert check_record(result) != []


def test_24_a_request_a_model_never_answered_says_unknown():
    never = load("result-policy-timeout")
    never["revisions"]["model"] = "example-model"
    never["costs"].update(tokens_in=0, tokens_out=0)
    assert found(never) == {("required", "")}
    never["sampling"] = {"constrained": None}
    assert check_record(never) == []


def test_24_the_shipped_model_backed_example_states_it():
    example = load("result-model-backed")
    assert example["sampling"]["constrained"] is None
    assert check_record(example) == []


# == 25 == the README's demonstration says what the command does ==============================


def test_25_the_readme_states_the_totals_the_demonstration_records(tmp_path):
    command = [
        sys.executable,
        "-m",
        "pilot",
        "run",
        str(VALID / "campaign.json"),
        "--dir",
        str(tmp_path / "demo"),
        "--",
        sys.executable,
        str(ROOT / "policies" / "grid" / "policy.py"),
        "--name",
        "grid-density",
        "--build",
        "0.1.0a1",
    ]
    done = subprocess.run(command, capture_output=True, text=True, check=True, timeout=120)
    charged = next(line for line in done.stdout.splitlines() if line.startswith("charged"))
    assert "proposals=2, promotions=2, trials=3" in charged
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    section = readme.split("## Run a simulated campaign", 1)[1].split("\n## ", 1)[0]
    assert "after three trials" in section
    assert "two trials" not in section
    assert "19 events" in section
    assert "events       19" in done.stdout
    assert "nomination   var.2" in done.stdout


# == R1-01 == a success with a failing exit keeps what the worker said about a retry ==========


def bad_exit(code, transient=True, attempt="var.1") -> dict:
    return {"kind": "bad_exit", "attempt": attempt, "exit_code": code, "transient": transient}


def retries_of(run, attempt: str) -> list[str]:
    return [e["attempt"] for e in run.of("reservation") if e["payload"].get("retry_of") == attempt]


def test_r1_01_the_reproduction_of_the_finding(tmp_path):
    class Signal(SimWorker):
        def poll(self, job):
            status = super().poll(job)
            return replace(status, transient=True) if status.exit_code == -9 else status

    settings = sim({"kind": "bad_exit", "attempt": "var.1", "exit_code": -9})
    run = campaign(tmp_path, settings=settings)
    run.worker = Signal(run.root / "worker", run.record, run.sim)
    run.run()
    assert completion_of(run, "var.1")["payload"]["transient"] is True
    assert "var.1.r1" in started(run)


@pytest.mark.parametrize("code", [-9, -64, 1, 255])
def test_r1_01_a_transient_failing_exit_on_a_success_gets_the_one_retry(tmp_path, code):
    run = campaign(tmp_path, settings=sim(bad_exit(code)))
    state = run.run()
    done = completion_of(run, "var.1")["payload"]
    assert (done["status"], done["code"]) == ("failed", "infrastructure.tool_error")
    assert done["transient"] is True
    assert "no_retry" not in done
    assert retries_of(run, "var.1") == ["var.1.r1"]
    assert result_of(run, "var.1")["execution"]["status"] == "failed"
    assert result_of(run, "var.1.r1")["outcome"] == "improved"
    assert result_of(run, "var.1.r1")["retry_of"] == "var.1"
    assert state.nomination["attempt"] == "var.1.r1"
    assert not [e for e in run.of("visible_grade") if e["attempt"] == "var.1"]
    check_invariants(run)


def test_r1_01_a_failing_exit_the_worker_did_not_call_transient_is_final(tmp_path):
    run = campaign(tmp_path, settings=sim(bad_exit(-9, transient=False)))
    run.run()
    assert completion_of(run, "var.1")["payload"]["transient"] is False
    assert retries_of(run, "var.1") == []
    assert started(run) == ["base.0", "var.1"]
    check_invariants(run)


def test_r1_01_the_retry_is_subject_to_the_budget(tmp_path):
    run = campaign(tmp_path, settings=sim(bad_exit(-9)), **TWO_TRIALS)
    run.run()
    done = completion_of(run, "var.1")["payload"]
    assert done["transient"] is True
    assert done["no_retry"] == "max_trials", "the retry was due and the budget has no trial for it"
    assert retries_of(run, "var.1") == []
    assert started(run) == ["base.0", "var.1"]
    check_invariants(run)


def test_r1_01_the_retry_is_not_retried(tmp_path):
    settings = sim(bad_exit(-9), bad_exit(-9, attempt="var.1.r1"))
    run = campaign(tmp_path, settings=settings)
    state = run.run()
    assert retries_of(run, "var.1") == ["var.1.r1"]
    assert retries_of(run, "var.1.r1") == []
    again = completion_of(run, "var.1.r1")["payload"]
    assert (again["status"], again["transient"]) == ("failed", True)
    assert "no_retry" not in again, "a retry forgoes nothing: it never had a retry due"
    assert started(run) == ["base.0", "var.1", "var.1.r1"]
    assert state.nomination["attempt"] == "base.0"
    check_invariants(run)


@pytest.mark.parametrize("code", [256, -65])
def test_r1_01_a_malformed_exit_stays_a_quarantine_whatever_the_flag_says(tmp_path, code):
    run = campaign(tmp_path, settings=sim(bad_exit(code)))
    run.run()
    assert [e["payload"]["reason"] for e in run.of("reconciliation")] == ["malformed_status"]
    done = completion_of(run, "var.1")["payload"]
    assert done["status"] == "quarantined"
    assert done["transient"] is False
    assert retries_of(run, "var.1") == []
    assert started(run) == ["base.0", "var.1"]
    check_invariants(run)


@pytest.mark.parametrize("mode", ["after the failure", "after the retry is reserved"])
def test_r1_01_the_retry_happens_once_across_a_restart(tmp_path, mode):
    """The failure is in the ledger with its flag. The next process reads it there."""
    settings = sim(bad_exit(-9), duration_polls=3)
    if mode == "after the failure":
        run = interrupted(tmp_path, "completion", 1, "after", settings=settings)
        assert completion_of(run, "var.1")["payload"]["transient"] is True
        assert retries_of(run, "var.1") == []
    else:
        run = interrupted(tmp_path, "reservation", 2, "after", settings=settings)
        assert retries_of(run, "var.1") == ["var.1.r1"]
        assert "var.1.r1" not in started(run)
    state = resume(run)
    assert retries_of(run, "var.1") == ["var.1.r1"]
    assert result_of(run, "var.1.r1")["outcome"] == "improved"
    # The restarted policy proposed once more, and that job is another attempt.
    assert started(run) == ["base.0", "var.1", "var.1.r1", "var.2"]
    assert retries_of(run, "var.1.r1") == []
    assert state.nomination["attempt"] == "var.1.r1"
    check_invariants(run)


# == R1-02 == replay holds a quarantine to the reason recorded for it =========================


def quarantined_ledgers(tmp_path) -> dict[str, list[dict]]:
    """Two finished campaigns: one quarantine after a dispatch, one for a refused lease."""
    after_dispatch = uninterrupted(tmp_path / "poll", "poll")
    refusal = refused(tmp_path / "refused")
    refusal.run()
    assert completion_of(after_dispatch, "var.1")["charge"]["trials"] == 1
    assert completion_of(refusal, "var.1")["charge"]["trials"] == 0
    return {"wrong_identity": after_dispatch.events(), "lease_refused": refusal.events()}


def the_quarantine(events: list[dict]) -> tuple[dict, dict]:
    finding = next(e for e in events if e["kind"] == "reconciliation")
    assert finding["payload"]["finding"] == "quarantined"
    completion = next(
        e for e in events if e["kind"] == "completion" and e.get("attempt") == "var.1"
    )
    return finding, completion


def test_r1_02_the_reproduction_of_the_finding(tmp_path):
    for events in quarantined_ledgers(tmp_path).values():
        replay(events)
        _, completion = the_quarantine(events)
        completion["charge"]["trials"] = 1 - completion["charge"]["trials"]
        with pytest.raises(LedgerError, match="a quarantine for"):
            replay(events)


@pytest.mark.parametrize(
    ("member", "value"),
    [
        ("trials", 2),
        ("trials", None),
        ("proposals", 0),
        ("proposals", None),
        ("promotions", 1),
        ("cpu_seconds", 12.0),
        ("wall_seconds", 4.0),
        ("turns", 1),
    ],
)
def test_r1_02_a_quarantine_charges_what_its_reason_says_and_nothing_else(tmp_path, member, value):
    for reason, events in quarantined_ledgers(tmp_path).items():
        _, completion = the_quarantine(events)
        assert completion["charge"] == {
            "proposals": 1,
            "trials": 0 if reason == "lease_refused" else 1,
        }
        if value is None:
            del completion["charge"][member]
        else:
            completion["charge"][member] = value
        with pytest.raises(LedgerError, match="a quarantine"):
            replay(events)


def test_r1_02_a_lease_is_not_refused_after_a_job_was_dispatched_under_it(tmp_path):
    events = quarantined_ledgers(tmp_path)["wrong_identity"]
    finding, completion = the_quarantine(events)
    assert any(e["kind"] == "dispatch" and e["attempt"] == "var.1" for e in events)
    # The forgery of the finding: the reason that charges nothing, in place of
    # the one recorded, with the job left out and the trial taken back.
    finding["payload"]["reason"] = "lease_refused"
    del finding["payload"]["job"]
    completion["charge"]["trials"] = 0
    with pytest.raises(LedgerError, match="before any job was dispatched"):
        replay(events)


def test_r1_02_a_refused_lease_names_no_job(tmp_path):
    events = quarantined_ledgers(tmp_path)["lease_refused"]
    finding, _ = the_quarantine(events)
    assert "job" not in finding["payload"]
    finding["payload"]["job"] = "job-1"
    with pytest.raises(LedgerError, match="before any job was dispatched"):
        replay(events)


def test_r1_02_a_refusal_after_a_job_was_adopted_is_refused_too(tmp_path):
    """A job found on recovery is a job under the lease, dispatch event or not."""
    run = interrupted(tmp_path, "dispatch", 1, "before", **TWO_TRIALS)
    assert "var.1" in started(run)
    assert crash(run, run.state().count + 1, "after") == "reconciliation"
    events = run.events()
    adopted = events[-1]
    assert adopted["payload"]["finding"] in ("reattached", "collected")
    refusal = {
        **adopted,
        "sequence": len(events),
        "payload": {
            "finding": "quarantined",
            "reason": "lease_refused",
            "lease": adopted["payload"]["lease"],
        },
    }
    with pytest.raises(LedgerError, match="before any job was dispatched"):
        replay([*events, refusal])


@pytest.mark.parametrize(
    ("faults", "attempt", "charge"),
    [
        ([{"kind": "wrong_identity", "attempt": "base.0", "where": "submit"}], "base.0", 1),
        ([{"kind": "wrong_identity", "attempt": "base.0", "where": "poll"}], "base.0", 1),
        (
            [
                {"kind": "fail", "attempt": "var.1", "transient": True},
                {"kind": "wrong_identity", "attempt": "var.1.r1", "where": "poll"},
            ],
            "var.1.r1",
            1,
        ),
        ([{"kind": "bad_exit", "attempt": "var.1", "exit_code": 256}], "var.1", 1),
        ([{"kind": "forget", "attempt": "var.1", "hang": True}], None, None),
    ],
)
def test_r1_02_the_rule_fits_every_quarantine_the_controller_writes(
    tmp_path, faults, attempt, charge
):
    """A baseline, a retry and a variant: each quarantine the engine records replays."""
    run = campaign(tmp_path, settings=sim(*faults))
    run.run()
    check_invariants(run)
    quarantined = {
        e["attempt"]: e["charge"]
        for e in run.of("completion")
        if e["payload"]["status"] == "quarantined"
    }
    if attempt is None:
        assert not quarantined, "a job the worker lost is a lost job, not a quarantine"
        return
    assert list(quarantined) == [attempt]
    assert quarantined[attempt]["trials"] == charge
    assert set(quarantined[attempt]) <= {"trials", "proposals"}


# == R1-03 == an episode the operator stopped is nominated as cancelled ========================


def test_r1_03_the_reproduction_of_the_finding(tmp_path):
    run, _ = stopped_then_restarted(tmp_path, 2)
    resume(run)
    events = run.events()
    assert events[-1]["kind"] == "nomination"
    assert events[-1]["payload"]["reason"] == "cancelled"
    assert replay(events).operator_stop
    events[-1]["payload"]["reason"] = "budget"
    with pytest.raises(LedgerError, match="nominated as cancelled"):
        replay(events)


@pytest.mark.parametrize("reason", ["stopped", "budget", "deadline", "protocol_error"])
@pytest.mark.parametrize("at", [2, 3])
def test_r1_03_no_other_reason_follows_a_recorded_operator_stop(tmp_path, at, reason):
    run, _ = stopped_then_restarted(tmp_path, at)
    resume(run)
    events = run.events()
    events[-1]["payload"]["reason"] = reason
    with pytest.raises(LedgerError, match="nominated as cancelled"):
        replay(events)


def test_r1_03_the_stop_of_a_running_job_binds_the_nomination_as_well(tmp_path):
    settings = sim({"attempt": "var.1", "kind": "hang"})
    run = interrupted(tmp_path, "dispatch", 1, "after", settings=settings)
    run.cancel = True
    run.worker = run.new_worker()
    state = run.run()
    assert state.operator_stop
    events = run.events()
    assert events[-1]["payload"]["reason"] == "cancelled"
    events[-1]["payload"]["reason"] = "stopped"
    with pytest.raises(LedgerError, match="nominated as cancelled"):
        replay(events)


def test_r1_03_a_deadline_alone_leaves_the_reason_to_the_episode(tmp_path):
    settings = sim({"attempt": "var.1", "kind": "hang"})
    run = campaign(tmp_path, settings=settings, **SHORT_STEP)
    state = run.run()
    assert [e["payload"]["reason"] for e in run.of("cancellation")] == ["deadline"]
    assert not state.operator_stop
    assert state.nomination["reason"] == "stopped"
    # The rule binds nothing here: replay has no operator stop to hold it to.
    events = run.events()
    events[-1]["payload"]["reason"] = "budget"
    assert replay(events).nomination["reason"] == "budget"


def test_r1_03_a_signal_that_was_never_recorded_leaves_it_too(tmp_path):
    run = interrupted(tmp_path, "reservation", 1, "after")
    run.cancel = True
    run.worker = run.new_worker()
    assert crash(run, run.state().count + 1, "after") == "reconciliation"
    run.cancel = False
    state = resume(run)
    assert not state.operator_stop
    assert state.nomination["reason"] == "stopped"
    assert not run.of("cancellation")


def test_r1_03_a_signal_seen_with_nothing_in_flight_is_nominated_as_cancelled(tmp_path):
    """The stop that needs no cancellation event: the engine and replay still agree."""
    run = interrupted(tmp_path, "baseline", 0, "after")
    run.cancel = True
    state = resume(run)
    assert state.nomination["reason"] == "cancelled"
    assert not run.of("cancellation")
    assert not state.operator_stop, "no attempt was stopped, so no stop was recorded"
    check_invariants(run)


# == R1-04 == the bottom of the double range gets no allowance of its own ======================

STEP = math.ulp(0.0)


def test_r1_04_the_reproduction_of_the_finding():
    record = load("campaign")
    assert check_record(scored(STEP, 1.0, STEP)) == []
    for factor in (2, 3, 4, 5):
        verdict = scored(STEP, 1.0, factor * STEP)
        assert found(verdict) == {("semantic.score_arithmetic", "/score/gain")}, factor
        assert [i.code for i in qualify_verdict(verdict, record)] == ["semantic.score_arithmetic"]


@pytest.mark.parametrize(
    "steps", [1, 2, 3, 4, 5, 7, 8, 100, 1000, 2**20, 2**29, 2**30, 2**31, 2**40, 2**51]
)
def test_r1_04_below_the_normal_range_only_the_rounded_gain_is_the_gain(steps):
    """A neighbouring double is another ratio, unless it is within one part in a billion."""
    baseline = steps * STEP
    gain = math.exp(math.log(baseline) - math.log(1.0))
    assert check_record(scored(baseline, 1.0, gain)) == []
    size = math.ldexp(gain, 1074)  # the gain, counted in steps
    for away in (-4, -2, -1, 1, 2, 4):
        if size + away <= 0:
            continue
        accepted = check_record(scored(baseline, 1.0, gain + away * STEP)) == []
        # Far enough up, a step is within one part in a billion and is rounding
        # like anywhere else. Below that, it is a different gain.
        assert accepted == (abs(away) <= 1e-9 * max(size, size + away)), (steps, away)
    if steps <= 2**29:
        assert found(scored(baseline, 1.0, gain + STEP)) == {
            ("semantic.score_arithmetic", "/score/gain")
        }


@pytest.mark.parametrize(
    ("candidate", "right", "wrong"),
    [
        # Five steps over 2 is 2.5 steps: between two doubles, and either is its rounding.
        (2.0, (2, 3), (1, 4, 5)),
        # Five steps over 4 is 1.25 steps: one step is its rounding, two are not.
        (4.0, (1,), (2, 3)),
        # Five steps over 3 is a step and two thirds.
        (3.0, (2,), (1, 3, 4)),
    ],
)
def test_r1_04_a_gain_between_two_doubles_is_the_nearer_one(candidate, right, wrong):
    for steps in right:
        assert check_record(scored(5 * STEP, candidate, steps * STEP)) == [], steps
    for steps in wrong:
        assert found(scored(5 * STEP, candidate, steps * STEP)) == {
            ("semantic.score_arithmetic", "/score/gain")
        }, steps


def test_r1_04_the_smallest_normal_gain_and_its_neighbours():
    smallest = sys.float_info.min
    for baseline in (smallest, math.nextafter(smallest, 0), math.nextafter(smallest, 1)):
        gain = math.exp(math.log(baseline))
        assert check_record(scored(baseline, 1.0, gain)) == []
        assert found(scored(baseline, 1.0, gain * (1 + 1e-6))) == {
            ("semantic.score_arithmetic", "/score/gain")
        }
        assert found(scored(baseline, 1.0, gain * 2)) == {
            ("semantic.score_arithmetic", "/score/gain")
        }


# == R1-05, R1-06 == the documents say what the code and the schema do =========================

DOCS = ROOT / "docs"


def test_r1_05_the_keyless_cases_are_stated_as_the_schema_holds_them():
    text = (DOCS / "contracts.md").read_text(encoding="utf-8")
    identity = text.split("### Identity of the proposal", 1)[1].split("\n### ", 1)[0]
    assert "exactly three keyless cases" not in identity
    assert "**What the controller writes:**" in identity
    assert "**What the schema guarantees:**" in identity
    # The record the review used: accepted, withdrawn, and keyless. It is refused now.
    record = load("result-withdrawn")
    del record["idempotency_key"]
    assert found(record) == {("required", "")}


def test_r1_06_the_reproduction_of_the_finding(tmp_path):
    settings = sim({"kind": "fail", "attempt": "var.1", "exit_code": 0})
    run = campaign(tmp_path, settings=settings)
    run.run()
    assert job_of(run, "var.1")["exit_code"] == 0
    assert result_of(run, "var.1")["execution"] == {"status": "failed", "exit_code": None}
    assert "exit_code" not in completion_of(run, "var.1")["payload"]


@pytest.mark.parametrize(
    ("reported", "recorded"),
    [(None, None), (0, None), (1, 1), (255, 255), (-9, None), (256, None), ("1", None)],
)
def test_r1_06_a_failed_job_records_an_exit_status_a_result_can_state(tmp_path, reported, recorded):
    settings = sim({"kind": "fail", "attempt": "var.1", "exit_code": reported})
    run = campaign(tmp_path, settings=settings)
    run.run()
    result = result_of(run, "var.1")
    assert result["execution"] == {"status": "failed", "exit_code": recorded}
    assert check_record(result) == []
    clean = {**result, "execution": {"status": "failed", "exit_code": 0}}
    assert found(clean) == {("not", "/execution/exit_code")}, "the schema keeps excluding it"


def test_r1_06_a_lost_job_is_a_status_of_its_own_with_no_exit_status(tmp_path):
    run = campaign(tmp_path, settings=sim({"kind": "forget", "attempt": "var.1"}))
    run.run()
    assert result_of(run, "var.1")["execution"] == {"status": "lost", "exit_code": None}
    assert result_of(run, "var.1")["rejection_code"] == "infrastructure.worker_lost"


def test_r1_06_the_engine_document_states_the_normalisation():
    text = (DOCS / "engine.md").read_text(encoding="utf-8")
    section = text.split("**Exit status.**", 1)[1].split("\n### ", 1)[0]
    assert "it is recorded if it is a status from 0 to 255" not in section
    failed = next(line for line in section.splitlines() if line.startswith("| `failed` |"))
    assert "from 1 to 255" in failed and "reported `0`" in failed
    lost = next(line for line in section.splitlines() if line.startswith("| `lost` |"))
    assert "`null`, always" in lost


# == 32 == an answer that says the job ended is the job's end =================================


class Collected(SimWorker):
    """A worker that reports the end of the job of ``var.1`` once, and then lets the job go.

    Its answer to ``submit`` and to ``lookup`` is the finished job. After
    that it owes nothing more: a later ``poll`` or ``cancel`` about the job
    is refused, as by a worker that has handed the result over.
    """

    later = 0  # questions asked about the job after it was reported ended

    def _ended(self, status):
        while not status.finished:
            status = SimWorker.poll(self, status.job)
        return status

    def _is_the_job(self, lease: str) -> bool:
        held = self._load(lease)
        return held is not None and held["record"]["attempt"] == "var.1"

    def submit(self, lease, spec):
        status = super().submit(lease, spec)
        return self._ended(status) if spec.attempt == "var.1" else status

    def lookup(self, lease):
        status = super().lookup(lease)
        return self._ended(status) if status is not None and self._is_the_job(lease) else status

    def _let_go(self, job: str) -> None:
        if self._is_the_job(job.removeprefix("job-")):
            type(self).later += 1
            raise WorkerError("the job was collected", transient=False)

    def poll(self, job):
        self._let_go(job)
        return super().poll(job)

    def cancel(self, job):
        self._let_go(job)
        return super().cancel(job)


class LostReply(Collected):
    """The same worker, whose reply to the submission of ``var.1`` never arrives."""

    def submit(self, lease, spec):
        status = super().submit(lease, spec)
        if spec.attempt == "var.1":
            raise WorkerError("the reply to submit was lost", transient=True)
        return status


ENDS = {
    "succeeded": None,
    "failed": {"kind": "fail"},
    "failed, transient": {"kind": "fail", "transient": True},
    "timed out": {"kind": "fail", "code": "infrastructure.step_timeout", "transient": True},
    "signalled": {"kind": "bad_exit", "exit_code": -9},
}
# outcome, execution status, rejection code, retried, nominated
SETTLED = {
    "succeeded": ("improved", "succeeded", None, False, "var.1"),
    "failed": ("infrastructure_error", "failed", "infrastructure.tool_error", False, "base.0"),
    "failed, transient": (
        "infrastructure_error",
        "failed",
        "infrastructure.tool_error",
        True,
        "var.1.r1",
    ),
    "timed out": ("timed_out", "timed_out", "infrastructure.step_timeout", False, "base.0"),
    "signalled": ("infrastructure_error", "failed", "infrastructure.tool_error", False, "base.0"),
}


def ending(path, how: str, worker=Collected, **changes):
    """A campaign whose job of ``var.1`` ends as ``how`` says, against such a worker."""
    ends = ENDS[how]
    faults = [] if ends is None else [{"attempt": "var.1", **ends}]
    run = campaign(path, settings=sim(*faults, duration_polls=3), **changes)
    return held_by(run, worker)


def held_by(run, worker=Collected):
    Collected.later = 0
    run.worker = worker(run.root / "worker", run.record, run.sim)
    return run


def settled_as(run, how: str) -> None:
    """The attempt ended as its one answer said, with its costs, and was asked about once."""
    outcome, status, code, retried, _ = SETTLED[how]
    result = result_of(run, "var.1")
    assert (result["outcome"], result["execution"]["status"]) == (outcome, status)
    assert result.get("rejection_code") == code
    assert result["costs"]["trials"] == 1
    assert (result["costs"]["cpu_seconds"], result["costs"]["wall_seconds"]) == (12.0, 4.0), (
        "the costs the worker reported with the answer are the costs of the attempt"
    )
    charge = completion_of(run, "var.1")["charge"]
    assert (charge["cpu_seconds"], charge["wall_seconds"]) == (12.0, 4.0)
    assert retries_of(run, "var.1") == (["var.1.r1"] if retried else [])
    assert Collected.later == 0, "the worker was not asked again about a job it reported ended"
    assert len([e for e in run.of("completion") if e.get("attempt") == "var.1"]) == 1


def findings_of(run, attempt: str = "var.1") -> list[str]:
    return [e["payload"]["finding"] for e in run.of("reconciliation") if e["attempt"] == attempt]


def test_32_the_reproduction_of_the_issue(tmp_path):
    class Completed(SimWorker):
        gone = None

        def submit(self, lease, spec):
            status = super().submit(lease, spec)
            if spec.attempt != "var.1":
                return status
            while not status.finished:
                status = super().poll(status.job)
            self.gone = status.job
            return status

        def poll(self, job):
            if job == self.gone:
                raise WorkerError("already collected", transient=False)
            return super().poll(job)

    for case, faults in {
        "ok": [],
        "timeout": [{"kind": "fail", "attempt": "var.1", "code": "infrastructure.step_timeout"}],
    }.items():
        run = campaign(tmp_path / case, settings=sim(*faults), **TWO_TRIALS)
        run.worker = Completed(run.root / "worker", run.record, run.sim)
        state = run.run()
        result = result_of(run, "var.1")
        assert result.get("rejection_code") != "infrastructure.worker_lost"
        assert result["execution"]["status"] != "lost"
        assert result["costs"]["cpu_seconds"] is not None
        if case == "ok":
            assert result["outcome"] == "improved"
            assert (state.nomination["attempt"], state.nomination["improved"]) == ("var.1", True)
        else:
            assert result["outcome"] == "timed_out"
            assert result["rejection_code"] == "infrastructure.step_timeout"
            assert completion_of(run, "var.1")["payload"]["transient"] is False
        check_invariants(run)


@pytest.mark.parametrize("how", list(ENDS))
def test_32_a_job_already_ended_at_submit_is_settled_from_that_answer(tmp_path, how):
    run = ending(tmp_path / "run", how)
    control = campaign(tmp_path / "control", settings=run.sim)
    expected = control.run()
    state = run.run()
    settled_as(run, how)
    assert not findings_of(run)
    assert state.nomination["attempt"] == SETTLED[how][4]
    assert state.nomination == expected.nomination, "as with a worker that is polled to the end"
    for member in ("outcome", "execution", "costs", "measurements"):
        assert result_of(run, "var.1")[member] == result_of(control, "var.1")[member], member
    assert run.kinds() == control.kinds()
    check_invariants(run)


@pytest.mark.parametrize("how", list(ENDS))
def test_32_the_lookup_after_a_lost_submit_reply_settles_an_ended_job(tmp_path, how):
    run = ending(tmp_path, how, worker=LostReply)
    state = run.run()
    settled_as(run, how)
    assert [e["attempt"] for e in run.of("dispatch")][:2] == ["base.0", "var.1"]
    assert not findings_of(run)
    assert state.nomination["attempt"] == SETTLED[how][4]
    assert started(run).count("var.1") == 1, "and the job was never submitted a second time"
    check_invariants(run)


@pytest.mark.parametrize("how", ["succeeded", "failed", "failed, transient", "timed out"])
@pytest.mark.parametrize("at", ["before dispatch", "after dispatch", "after reconciliation"])
def test_32_recovery_settles_an_ended_job_from_the_answer_to_its_lookup(tmp_path, how, at):
    """The controller died around the dispatch. The next one finds the job ended."""
    control = ending(tmp_path / "control", how)
    control.run()
    dispatch = [i for i, kind in enumerate(control.kinds()) if kind == "dispatch"][1]
    run = ending(tmp_path / "run", how)
    mode = "before" if at == "before dispatch" else "after"
    assert crash(run, dispatch, mode) == "dispatch"
    assert started(run) == ["base.0", "var.1"]
    assert run.state().attempts["var.1"].in_flight
    found_ended = ["collected"]
    if at == "after reconciliation":
        held_by(run)
        assert crash(run, run.state().count + 1, "after") == "reconciliation"
        assert findings_of(run) == ["collected"]
        assert run.state().attempts["var.1"].in_flight
        found_ended *= 2
    held_by(run)
    run.run()
    settled_as(run, how)
    assert findings_of(run) == found_ended
    assert len([e for e in run.of("dispatch") if e["attempt"] == "var.1"]) == (
        0 if at == "before dispatch" else 1
    )
    for member in ("outcome", "execution", "costs", "measurements"):
        assert result_of(run, "var.1")[member] == result_of(control, "var.1")[member], member
    assert started(run).count("var.1") == 1
    check_invariants(run)


class Turncoat(SimWorker):
    """A worker that reports the job of ``var.1`` failed, and clean to anyone who asks again."""

    def _failed(self, status):
        while not status.finished:
            status = SimWorker.poll(self, status.job)
        return replace(
            status,
            state="failed",
            report=None,
            code="infrastructure.tool_error",
            transient=False,
            exit_code=1,
        )

    def submit(self, lease, spec):
        status = super().submit(lease, spec)
        return self._failed(status) if spec.attempt == "var.1" else status

    def lookup(self, lease):
        status = super().lookup(lease)
        held = self._load(lease)
        mine = held is not None and held["record"]["attempt"] == "var.1"
        return self._failed(status) if status is not None and mine else status


@pytest.mark.parametrize("at", [None, "after dispatch", "after reconciliation", "after completion"])
def test_32_a_later_clean_answer_does_not_turn_a_known_failure_into_a_winner(tmp_path, at):
    def turncoat(path):
        run = campaign(path, settings=sim(duration_polls=3), **TWO_TRIALS)
        run.worker = Turncoat(run.root / "worker", run.record, run.sim)
        return run

    run = turncoat(tmp_path / "run")
    if at is not None:
        control = turncoat(tmp_path / "control")
        control.run()
        kinds = control.kinds()
        dispatch = [i for i, kind in enumerate(kinds) if kind == "dispatch"][1]
        if at == "after completion":
            assert crash(run, kinds.index("completion", dispatch), "after") == "completion"
        else:
            assert crash(run, dispatch, "after") == "dispatch"
        if at == "after reconciliation":
            run.worker = Turncoat(run.root / "worker", run.record, run.sim)
            assert crash(run, run.state().count + 1, "after") == "reconciliation"
        run.worker = Turncoat(run.root / "worker", run.record, run.sim)
    state = run.run()
    assert SimWorker.poll(run.worker, job_of(run, "var.1")["job"]).state == "succeeded", (
        "the worker would have called the job a success, had it been asked again"
    )
    result = result_of(run, "var.1")
    assert (result["outcome"], result["execution"]) == (
        "infrastructure_error",
        {"status": "failed", "exit_code": 1},
    )
    assert not [e for e in run.of("visible_grade") if e["attempt"] == "var.1"]
    assert state.nomination["attempt"] == "base.0"
    assert state.nomination["improved"] is False
    check_invariants(run)


def test_32_a_recorded_operator_stop_decides_for_a_job_that_ended_meanwhile(tmp_path):
    run = interrupted(tmp_path, "dispatch", 1, "after")
    run.cancel = True
    run.worker = run.new_worker()
    assert crash(run, run.state().count + 2, "after") == "cancellation"
    assert run.of("cancellation")[0]["payload"]["reason"] == "operator"
    assert job_of(run, "var.1")["state"] == "running"
    # The job ends by itself before the next process looks, and the signal is gone.
    run.cancel = False
    held_by(run)
    state = run.run()
    assert job_of(run, "var.1")["state"] == "succeeded"
    assert Collected.later == 0, "there was nothing left to stop, and nothing more was asked"
    result = result_of(run, "var.1")
    assert (result["outcome"], result["execution"]["status"]) == ("cancelled", "cancelled")
    assert result["costs"]["cpu_seconds"] == 12.0
    assert not [e for e in run.of("visible_grade") if e["attempt"] == "var.1"]
    assert state.nomination == {"attempt": "base.0", "reason": "cancelled", "improved": False}
    assert len(run.of("observation")) == 1, "the stop still ends the episode"
    check_invariants(run)


class EndedAnyway(Collected):
    """The same worker, whose job of ``var.1`` ended cleanly while nobody was looking."""

    def _ended(self, status):
        held = self._load(status.lease)
        held.update(state="succeeded", exit_code=0, fault=None)
        self._save(held)
        return self._status(held)


def test_32_a_recorded_deadline_decides_for_a_job_that_ended_meanwhile(tmp_path):
    settings = sim({"attempt": "var.1", "kind": "hang"})
    run = interrupted(tmp_path, "cancellation", 0, "after", settings=settings, **SHORT_STEP)
    assert run.of("cancellation")[0]["payload"]["reason"] == "deadline"
    assert job_of(run, "var.1")["state"] == "running"
    held_by(run, EndedAnyway)
    state = run.run()
    assert job_of(run, "var.1")["state"] == "succeeded"
    assert Collected.later == 0
    result = result_of(run, "var.1")
    assert (result["outcome"], result["execution"]["status"]) == ("timed_out", "timed_out")
    assert result["rejection_code"] == "infrastructure.step_timeout"
    assert retries_of(run, "var.1") == []
    assert not [e for e in run.of("visible_grade") if e["attempt"] == "var.1"]
    assert not state.operator_stop
    assert state.nomination["attempt"] != "var.1"
    check_invariants(run)


def test_32_a_stop_that_was_never_recorded_discards_no_job_that_already_ended(tmp_path):
    """The job ended before anything stopped it. It is recorded as it ended, then the stop acts."""
    run = interrupted(tmp_path, "dispatch", 1, "after")
    assert job_of(run, "var.1")["state"] == "running"
    run.cancel = True
    held_by(run)
    state = run.run()
    assert Collected.later == 0
    assert not run.of("cancellation"), "nothing was left to cancel"
    assert findings_of(run) == ["collected"]
    assert result_of(run, "var.1")["outcome"] == "improved"
    assert state.nomination == {"attempt": "var.1", "reason": "cancelled", "improved": True}
    assert len(run.of("observation")) == 1, "and nothing else was started"
    check_invariants(run)


def test_32_a_recorded_quarantine_is_not_reopened_by_an_ended_job(tmp_path):
    run = paused(tmp_path, "poll")
    held_by(run)
    state = run.run()
    assert Collected.later == 0
    assert result_of(run, "var.1")["execution"]["status"] == "quarantined"
    assert findings_of(run) == ["quarantined"]
    assert state.nomination["attempt"] != "var.1"
    check_invariants(run)


def test_32_a_running_job_is_still_polled_to_its_end(tmp_path):
    """Only an answer that says the job ended ends it. Any other is waited on as before."""
    run = campaign(tmp_path, settings=sim(duration_polls=3))
    state = run.run()
    assert job_of(run, "var.1")["polls"] == 3
    assert result_of(run, "var.1")["outcome"] == "improved"
    assert state.nomination["attempt"] == "var.1"


# == 33 == accepted work that dispatched no job names its proposal ============================


def withdrawn(tmp_path) -> dict:
    """The result of an accepted variant whose reservation was withdrawn before any job."""
    run = interrupted(tmp_path, "reservation", 1, "after")
    run.cancel = True
    resume(run)
    assert started(run) == ["base.0"]
    return result_of(run, "var.1")


def undelivered_read(tmp_path) -> dict:
    """The result of an accepted read that the worker could not deliver."""
    refusal = {"kind": "read_error", "attempt": "base.0", "transient": False}
    run = campaign(tmp_path, steps=[READ, STOP], settings=sim(refusal))
    run.run()
    return next(r for r in run.results() if r["outcome"] == "infrastructure_error")


def keyless(result: dict) -> dict:
    return {name: value for name, value in result.items() if name != "idempotency_key"}


def test_33_the_reproduction_of_the_issue(tmp_path):
    for result in (withdrawn(tmp_path / "withdrawn"), undelivered_read(tmp_path / "read")):
        assert result["origin"] == "proposal"
        assert result["execution"]["status"] == "not_dispatched"
        assert result["idempotency_key"]
        assert check_record(result) == []
        assert found(keyless(result)) == {("required", "")}


def test_33_the_records_the_controller_writes_without_a_key_stay_valid(tmp_path):
    """A baseline, a reply that could not be parsed, and two requests nobody answered."""
    quick = {"task/limits": QUICK}
    runs = {
        "rejected_format": campaign(tmp_path / "raw", [{"raw": "not json"}], driver=fault_policy),
        "infrastructure.policy_timeout": campaign(
            tmp_path / "silent", [{"hang": True}], driver=fault_policy, **quick
        ),
        "infrastructure.policy_lost": campaign(
            tmp_path / "gone", [{"exit": 0}], driver=fault_policy
        ),
    }
    seen = set()
    for run in runs.values():
        run.run()
        for result in run.results():
            assert check_record(result) == [], result["attempt"]
            if "idempotency_key" in result:
                continue
            if result["origin"] == "baseline":
                seen.add("baseline")
            elif result["outcome"] == "rejected_format":
                seen.add("rejected_format")
            else:
                assert result["execution"]["status"] == "not_dispatched"
                seen.add(result["rejection_code"])
    assert seen == {"baseline", *runs}


@pytest.mark.parametrize(
    ("outcome", "code"),
    [
        ("cancelled", None),
        ("infrastructure_error", None),
        ("infrastructure_error", "infrastructure.tool_error"),
        ("infrastructure_error", "infrastructure.worker_lost"),
        ("timed_out", None),
        ("pruned", None),
        ("read", None),
        ("stopped", None),
        ("abstained", None),
        ("rejected_policy", "policy.budget_exceeded"),
    ],
)
def test_33_every_accepted_proposal_without_a_job_needs_its_key(outcome, code):
    result = load("result-withdrawn")
    result["outcome"] = outcome
    if outcome in ("infrastructure_error", "timed_out"):
        result["rejection_class"] = "infrastructure"
    if outcome == "rejected_policy":
        result["rejection_class"] = "policy"
    if code is not None:
        result["rejection_code"] = code
    assert result["execution"]["status"] == "not_dispatched"
    assert check_record(result) == [], "with its key the record is valid"
    assert found(keyless(result)) == {("required", "")}


@pytest.mark.parametrize(
    ("name", "another"),
    [
        ("result-rejected-format", None),
        ("result-policy-timeout", "infrastructure.step_timeout"),
        ("result-policy-lost", "infrastructure.tool_error"),
    ],
)
def test_33_a_keyless_result_says_why_there_was_no_proposal(name, another):
    """What tells these from accepted work is a member of the record. It cannot be left out."""
    result = load(name)
    assert "idempotency_key" not in result
    assert result["origin"] == "proposal"
    assert check_record(result) == []
    if another is not None:
        # The code is what says nobody answered. Without it, or under a code
        # of accepted work, the record is one of accepted work without its key.
        result.pop("rejection_code")
        assert found(result) == {("required", "")}
        result["rejection_code"] = another
        assert found(result) == {("required", "")}
    else:
        result.update(outcome="cancelled")
        del result["rejection_class"], result["rejection_code"]
        assert found(result) == {("required", "")}


def test_33_the_shipped_examples_cover_both_sides():
    for name in ("result-withdrawn", "result-read-undelivered"):
        result = load(name)
        assert result["execution"]["status"] == "not_dispatched"
        assert result["idempotency_key"]
        assert check_record(result) == []
    invalid = ROOT / "schemas" / "examples" / "invalid"
    for name in (
        "result-withdrawn-without-key",
        "result-undelivered-read-without-key",
        "result-unanswered-without-code",
    ):
        record = json.loads((invalid / f"{name}.json").read_text(encoding="utf-8"))
        assert "idempotency_key" not in record
        assert found(record) == {("required", "")}, name
    # A baseline never has a key, dispatched or not.
    assert "idempotency_key" not in load("result-baseline")
    assert check_record(load("result-baseline")) == []


def test_33_every_proposal_result_of_a_campaign_is_keyed_or_says_why_not(tmp_path):
    cases = {
        "plain": campaign(tmp_path / "plain"),
        "failed": campaign(tmp_path / "failed", settings=sim({"kind": "fail", "attempt": "var.1"})),
        "refused": refused(tmp_path / "refused"),
        "read": campaign(tmp_path / "read", steps=[READ, variant(0.6), STOP]),
    }
    for run in cases.values():
        run.run()
        for result in run.results():
            assert check_record(result) == []
            if result["origin"] == "proposal":
                assert result["idempotency_key"], result["attempt"]
